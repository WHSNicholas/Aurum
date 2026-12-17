# -------------------------------------------------------------------------------------------------------------------- #
#                                                        Aurum                                                         #
#                                                    GUI - Services                                                    #
# -------------------------------------------------------------------------------------------------------------------- #
"""
Give the desktop one workspace-aware interface to Aurum's existing workflows.

Each operation opens and closes its own database connection, allowing the window to run it in a worker.
Reading a snapshot is strictly read-only. Explicit actions save inputs, import PDFs, run accounting or
generate reports; no operation shells out to a command or derives its result from terminal output.
"""

# %% 0. Preamble ---------------------------------------------------------------------------------------------
# Imports
from contextlib import ExitStack, closing
from dataclasses import asdict
from decimal import Decimal
from datetime import date
from functools import cache, partial
from pathlib import Path
import sqlite3
from uuid import uuid4

# Aurum imports
from aurum.ai.chatgpt import connect, connection_status
from aurum.database.database import _check_schema
from aurum.database.journal import load_journal_entries
from aurum.database.manual import load_opening_entry_ids, submit_manual_input, submit_review_responses
from aurum.database.memory import remember_text
from aurum.database.market_history import load_latest_market_quotes, load_market_history
from aurum.database.reviews import (
    discard_review, list_guidance_cases, load_guidance_assessments, submit_review,
)
from aurum.finance.accounts import AccountType, load_accounts
from aurum.finance.budget import BudgetProjector, budget_transaction_counts
from aurum.finance.dates import reporting_month
from aurum.finance.investments import holdings_as_of, price_symbol
from aurum.finance.manual import ManualInput
from aurum.finance.reports import ReportSettings, build_reports, load_report_settings, resolve_period
from aurum.gui.theme import resolve_gui_theme
from aurum.workflows.analysis import build_analysis_history
from aurum.workflows.configuration import (
    initialise_workspace, load_workspace_models, save_configurations, validate_configuration_changes,
)
from aurum.workflows.security_validation import validate_security_symbols
from aurum.workflows.editing import EditorRead, apply_journal_edit, editor_snapshot, load_journal_edit
from aurum.workflows.opening import load_bank_openings, save_bank_opening
from aurum.workflows.journal import (
    DEFAULT_MODEL, JournalRead, journal_client, journal_snapshot, learn_from_reviews, process_journal,
)
from aurum.workflows.market_history import update_market_history
from aurum.workflows.reports import (
    generate_reports, investment_review_items, report_filenames, resolve_output_directory,
)
from aurum.workflows.report_view import load_report_view
from aurum.workflows.statements import import_statements, stage_statements, statement_completion


# %% 1. Desktop Operations -----------------------------------------------------------------------------------
class WorkspaceService:
    """
    Resolve every desktop operation against one explicitly selected local workspace.
    """

    def __init__(self, workspace: Path) -> None:
        """
        Retain paths without creating files or opening a database.
        """
        self.root = Path(workspace).resolve()
        self.config = self.root / "config"
        self.data = self.root / "data"
        self.database = self.data / "aurum.sqlite3"
        self._prepared_statements = {}
        self._statement_metadata = {}
        self._display_models = None
        self._bank_connections = {}
        self._bank_sync_error = ""

    def default_month(self) -> str:
        """
        Prefer the latest posted accounting month, then the latest imported date, then the current month.
        """
        latest = None
        if self.database.is_file():
            with closing(self._connection(read_only=True)) as connection:
                row = connection.execute("SELECT MAX(date) FROM journal WHERE status = 'posted'").fetchone()
                latest = row[0] if row else None
                if not latest:
                    latest = connection.execute("SELECT MAX(date) FROM transactions").fetchone()[0]
        value = min(date.fromisoformat(latest), date.today()) if latest else date.today()
        year, month = reporting_month(value)
        return f"{year:04d}-{month:02d}"

    def release_bank_session(self, connection_token: str | None) -> None:
        """
        Release only an explicitly abandoned checked credential, without network or persistence work.
        """
        if connection_token:
            self._bank_connections.pop(connection_token, None)

    def snapshot(
        self, month: str, *, include_activity: bool = False, include_analysis: bool = False, cancelled=None,
    ) -> dict:
        """
        Read the working month and any visible history from the same read-only transaction.
        """
        period = resolve_period([], month=month)
        missing = [
            f"config/{kind}.yaml" for kind in ("accounts", "securities", "budget", "reports")
            if not (self.config / f"{kind}.yaml").is_file()
        ]
        if not self.database.is_file():
            missing.append("data/aurum.sqlite3")
        result: dict = {
            "ready": False, "missing_files": missing, "month": month,
            "period_start": period.start_date.isoformat(), "period_end": period.end_date.isoformat(),
            "cutoff": period.cutoff.isoformat(),
            "transactions": [], "reviews": [], "manuals": [], "entries": [], "counts": {}, "imports": [],
            "investment_reviews": [], "investment_reviews_error": "",
            "owner_name": "", "financials": {}, "financial_transaction_counts": {}, "bank_openings": {},
            "net_worth_unpriced_holdings": [], "net_worth_price_dates": [],
            "posted_entry_count": 0,
            "bank_feed": {"configured": False, "auto_sync": False, "mappings": [], "conflicts": []},
            "statement_folder": str(self.data / "bank_statements"),
            "report_paths": [str(self.data / "reports" / month / name) for name in report_filenames(month)],
        }
        try:
            result["auth"] = connection_status(self.data / "ai")
        except (OSError, ValueError, RuntimeError) as error:
            result["auth"] = {"error": str(error)}
        if missing:
            return result
        try:
            accounts, securities, budget = self._models(reuse=True)
            settings = load_report_settings(self.config / "reports.yaml", accounts)
            result["owner_name"] = settings.owner_name
            output = resolve_output_directory(settings, self.root)
            result["report_paths"] = [str(output / month / name) for name in report_filenames(month)]
            result["report_view"], result["report_view_notice"] = load_report_view(output / month, month)
            with closing(self._connection(read_only=True)) as connection:
                connection.execute("BEGIN")
                tables = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )}
                if not {"transactions", "journal", "imports", "manual_entries", "review_actions"} <= tables:
                    result["missing_files"].append("database tables")
                    result["error"] = "Create the missing workspace tables before importing or processing."
                    return result
                journal = JournalRead(connection, accounts, securities)
                result.update(journal_snapshot(
                    connection, accounts, period=period, securities=securities, budget=budget,
                    snapshot=journal,
                ))
                result["bank_feed"] = {**journal.feed, "connection_error": self._bank_sync_error}
                result["bank_feed"]["review_conflicts"] = [
                    item for item in result["bank_feed"].get("conflicts", [])
                    if str(item.get("review_date") or item.get("date") or "") <= period.cutoff.isoformat()
                ]
                _add_feed_sources(result, result["bank_feed"])
                entries = journal.entries
                symbols = {}
                for holding in holdings_as_of(entries, period.cutoff):
                    security = securities.by_id(holding.security_id)
                    try:
                        symbols[security.id] = price_symbol(security)
                    except ValueError:
                        # Keep holdings without an AUD provider symbol at their recorded value.
                        continue
                quotes = load_latest_market_quotes(connection, self.root, period.cutoff, symbols)
                opening_ids = load_opening_entry_ids(connection)
                result["bank_openings"] = load_bank_openings(
                    connection, accounts, settings.capital_account, entries=entries, opening_ids=opening_ids,
                )
                reports = build_reports(
                    entries, accounts, settings, period, quotes=quotes, securities=securities,
                    budget_settings=budget,
                    opening_entry_ids=opening_ids,
                )
                budget_report = reports.budget_report
                project = _activity_projector(journal, accounts, budget, opening_ids, reuse=include_activity)
                result["budget_reviews"] = _budget_review_items(
                    budget_report, journal, accounts, budget, project,
                )
                result["budget_provisional"] = bool(budget_report.issues)
                result["financials"] = {
                    "net_worth": reports.balance_sheet.net_worth,
                    "income": budget_report.total_income, "expenses": budget_report.total_expenses,
                    "savings": budget_report.total_savings,
                }
                result["net_worth_unpriced_holdings"] = [
                    position.name for position in reports.investment_report.positions
                    if position.security_key is not None and position.market_value is None
                ]
                result["net_worth_price_dates"] = [
                    {"name": position.name, "price_date": position.price_date.isoformat()}
                    for position in reports.investment_report.positions
                    if position.price_date is not None and position.market_value is not None
                ]
                result["posted_entry_count"] = sum(entry.date <= period.cutoff for entry in entries)
                financial_counts = budget_transaction_counts(
                    entries, accounts, budget, period, opening_entry_ids=opening_ids,
                )
                try:
                    result["investment_reviews"] = investment_review_items(
                        connection, accounts, settings, period.cutoff, entries=entries,
                    )
                except Exception as error:
                    from aurum.gui.background import error_message
                    result["investment_reviews_error"] = error_message(error)
                _add_budget_statuses(result, entries, project, period.cutoff)
                import_rows = [
                    dict(zip(("source_hash", "source_file", "imported_at", "parsed_count", "inserted_count"), row))
                    for row in connection.execute(
                        "SELECT source_hash, source_file, imported_at, parsed_count, inserted_count "
                        "FROM imports ORDER BY imported_at DESC, rowid DESC"
                    )
                ]
                history = {}
                for record in import_rows:
                    history.setdefault(record["source_file"], {
                        key: value for key, value in record.items() if key != "source_hash"
                    })
                result["imports"] = list(history.values())
                if include_analysis:
                    # Hand off detached inputs to the cancellable history job after releasing SQLite.
                    try:
                        result["analysis_inputs"] = {
                            "entries": entries, "accounts": accounts, "securities": securities,
                            "settings": settings, "budget": budget, "opening_entry_ids": opening_ids,
                            "quotes": load_market_history(connection, self.root, period.cutoff),
                        }
                    except (OSError, ValueError, sqlite3.Error):
                        # Let Analysis retry separately so the other pages remain available.
                        pass
                if include_activity:
                    # A cancelled or unavailable history must leave the valid monthly view usable.
                    try:
                        result["activity"] = self._activity_history(
                            connection, accounts, securities, budget, settings, journal, project, cancelled,
                        )
                    except Exception as error:
                        from aurum.gui.background import error_message
                        result["activity"] = None
                        result["activity_error"] = error_message(error)
            result["statement_completion"] = statement_completion(
                month, accounts, self.data / "bank_statements", import_rows,
                metadata_cache=self._statement_metadata,
                feed_mappings=result.get("bank_feed", {}).get("mappings", []),
            )
            _feed_completion(result, period)
            result["financial_transaction_counts"] = financial_counts
            result.update(_workspace_appearance(settings))
            result["ready"] = True
        except (OSError, ValueError, sqlite3.Error) as error:
            from aurum.gui.background import error_message
            result["error"] = error_message(error)
        return result

    def run(self, action: str, payload: dict, month: str, progress, cancelled) -> dict:
        """
        Dispatch one explicit desktop action and return a structured result for its page.
        """
        if cancelled():
            if action.startswith("redbark_"):
                from aurum.banking.redbark import RedbarkCancelled
                raise RedbarkCancelled("Bank action stopped. No new work was started.")
            return {"message": "Stopped before starting."}
        if action == "reload_entry_editor":
            action = "open_entry_editor"
        if action == "save_setup":
            return self._save_setup(payload, cancelled)
        if action == "load_activity_history":
            return self._load_activity_history(cancelled)
        if action == "load_analysis":
            return self._load_analysis(month, cancelled, payload.get("inputs"))
        if action == "update_analysis_prices":
            return self._update_analysis_prices(
                month, payload["start"], progress, cancelled, payload.get("holdings"),
            )
        if action == "initialise":
            initialise_workspace(self.root)
            return {"message": "Workspace ready. Add your bank and category accounts in Setup."}
        if action in {"connect_chatgpt", "save_model"}:
            return self._chatgpt(action, payload, progress, cancelled)
        if action.startswith("redbark_"):
            return self._redbark(action, payload, month, progress, cancelled)
        if action == "stage_statements":
            results = stage_statements(
                payload["paths"], load_accounts(self.config / "accounts.yaml"),
                self.data / "bank_statements", progress=progress, cancelled=cancelled,
                prepared_statements=self._prepared_statements,
            )
            failed = sum(result.status == "failed" for result in results)
            ready = len(results) - failed
            return {
                "message": f"{ready} PDF(s) ready to import. {failed} could not be prepared.",
                "data": [dict(asdict(result), source_path=str(result.source_path), path=str(result.path))
                         for result in results],
            }
        editor_actions = {"open_entry_editor", "open_manual_editor", "reload_manual_editor"}
        accounts, securities, budget = self._models(reuse=action in editor_actions)
        if action == "import_statements":
            results = import_statements(
                payload["paths"], accounts, self.database, managed_folder=self.data / "bank_statements",
                progress=progress, cancelled=cancelled,
                prepared_statements=self._prepared_statements,
            )
            inserted = sum(result.inserted for result in results)
            failed = sum(result.status == "failed" for result in results)
            return {
                "message": f"Added {inserted} transactions. {failed} file(s) failed.",
                "data": [dict(asdict(result), path=str(result.path)) for result in results],
            }
        if action == "generate_reports":
            result = generate_reports(
                accounts_path=self.config / "accounts.yaml", securities_path=self.config / "securities.yaml",
                settings_path=self.config / "reports.yaml", budget_path=self.config / "budget.yaml",
                database_path=self.database, workspace=self.root, month=month, progress=progress,
            )
            reasons = list(dict.fromkeys(
                reason for report in (
                    result.reports.balance_sheet, result.reports.income_statement,
                    result.reports.budget_report, result.reports.investment_report,
                ) for reason in report.draft_reasons
            ))
            return {
                "message": f"Four {'draft ' if reasons else ''}PDFs saved to {result.paths[0].parent}.",
                "paths": list(map(str, result.paths)), "draft_reasons": reasons,
                "report_view": result.view_snapshot,
            }
        with closing(self._connection(read_only=action in editor_actions)) as connection:
            if action in editor_actions:
                connection.execute("BEGIN")
                period = resolve_period([], month=month)
                editor_read = EditorRead(connection, accounts)
                snapshot = editor_snapshot(
                    connection, accounts, payload.get("manual_entry_id"), snapshot=editor_read,
                )
                record = next((
                    row for row in snapshot["manuals"]
                    if row["manual_entry_id"] == payload.get("manual_entry_id")
                ), None)
                manual_view = action in {"open_manual_editor", "reload_manual_editor"}
                replace_sources = payload.get("replace_unposted_sources", False)
                expected_manual_revision = payload.get("manual_context_revision")
                if action == "reload_manual_editor" and payload.get("reload_saved") is True:
                    expected_manual_revision = None
                elif replace_sources and not isinstance(expected_manual_revision, str):
                    raise ValueError("Reload the manual entry before changing its bank transactions.")
                sources = tuple(payload.get("source_ids", ()))
                if payload.get("transaction_id"):
                    sources += (payload["transaction_id"],)
                initial_date = payload.get("date")
                if not initial_date and not payload.get("manual_entry_id") and not sources:
                    initial_date = min(period.end_date, date.today())
                if manual_view and record and record.get("is_savings"):
                    context = {
                        "manual_entry_id": record["manual_entry_id"],
                        "entry": {"date": record["date"], "lines": []},
                        "direct_unavailable": "This historical savings allocation is inactive. "
                        "Savings now follow posted cash movements automatically.",
                    }
                else:
                    context = load_journal_edit(
                        connection, payload.get("journal_entry_id"), accounts,
                        securities=securities, budget=budget, manual_id=payload.get("manual_entry_id"),
                        source_ids=sources, date=initial_date,
                        replace_unposted_sources=replace_sources, manual_revision=expected_manual_revision,
                        snapshot=editor_read,
                    )
                context["transactions"] = snapshot["transactions"]
                from aurum.database.bank_feeds import feed_snapshot
                feed = feed_snapshot(connection)
                _add_feed_sources(context, feed)
                line_number = payload.get("line_number")
                if type(line_number) is int and line_number > 0:
                    context["focus_line_number"] = line_number
                settings = load_report_settings(self.config / "reports.yaml", accounts)
                if context.get("investment_disposals"):
                    context["investment_disposals"]["unrealised_account_key"] = settings.unrealised_gains_account
                context.update({
                    "accounts": [
                        {"id": str(item.id), "key": item.key, "name": item.name,
                         "account_type": item.account_type.value, "is_bank": item.bank_details is not None,
                         "bank_details": item.bank_details is not None}
                        for item in accounts.accounts.values()
                    ],
                    "account_investments": [
                        str(accounts.accounts[key].id) for key in settings.account_investments
                    ],
                    "unrealised_gains_account_id": str(
                        accounts.accounts[settings.unrealised_gains_account].id
                    ),
                })
                if manual_view:
                    context.update({
                        "manual_composer": True,
                        "mode": payload.get("mode", (record or {}).get("entry_mode", "instruction")),
                        "manual_record": record or {
                            "manual_entry_id": context["manual_entry_id"],
                            "date": context["entry"]["date"],
                            "source_transactions": context.get("source_ids", []),
                        },
                        "snapshot": {**snapshot, "period_end": period.end_date.isoformat()},
                        "reload_instruction": bool(payload.get("reload_instruction")),
                    })
                return {"message": "Journal editor ready.", "editor": context}
            if action == "save_bank_opening":
                settings = load_report_settings(self.config / "reports.yaml", accounts)
                return save_bank_opening(
                    connection, payload, accounts, settings.capital_account,
                    securities=securities, budget=budget,
                )
            if action == "apply_journal_edit":
                settings = load_report_settings(self.config / "reports.yaml", accounts)
                entry = apply_journal_edit(
                    connection, payload, accounts, securities=securities, budget=budget,
                    unrealised_account_key=settings.unrealised_gains_account,
                )
                return {
                    "message": "Journal entry saved. No AI request was made.",
                    "journal_entry_id": str(entry.id),
                }
            if action == "save_reviews":
                answers = payload.get("answers", [])
                manual_answers = payload.get("manual_answers", [])
                submit_review_responses(connection, accounts, answers=answers, manual_answers=manual_answers)
                review_ids = ["bank:" + answer["transaction_id"] for answer in answers]
                review_ids.extend("manual:" + answer["manual_entry_id"] for answer in manual_answers)
                count = len(review_ids)
                return {
                    "transaction_ids": [answer["transaction_id"] for answer in answers],
                    "manual_entry_ids": [answer["manual_entry_id"] for answer in manual_answers],
                    "review_ids": review_ids,
                    "message": f"{count} response{'s' if count != 1 else ''} saved. Process to apply." + (
                        " Memory saved." if any(
                            remember_text(item["text"]) for item in answers + manual_answers
                        ) else ""
                    ),
                }
            if action in {"save_review", "discard_review"}:
                operation = submit_review if action == "save_review" else discard_review
                operation(connection, accounts, **payload)
                return {
                    "transaction_id": payload["transaction_id"],
                    "message": ("Answer saved. Process the month to apply it." + (
                        " Memory saved." if remember_text(payload["text"]) else ""
                    )) if action == "save_review"
                    else "Pending answer discarded; posted accounting is unchanged.",
                }
            if action == "save_manual":
                submission = ManualInput.model_validate(payload)
                submit_manual_input(connection, submission, accounts)
                return {"message": "Manual instruction saved. Process the month to apply it." + (
                            " Memory saved." if any(remember_text(text) for text in (
                                submission.instruction, submission.human_response,
                            )) else ""
                        ),
                        "manual_entry_id": str(submission.id)}
            if action == "process_journal":
                return self._process(
                    connection, accounts, securities, budget, month, progress, cancelled,
                )
        raise ValueError(f"Unknown desktop action: {action}")

    def _connection(self, *, read_only: bool = False) -> sqlite3.Connection:
        """
        Open only an existing compatible database; creation belongs to explicit workspace setup.
        """
        mode = "ro" if read_only else "rw"
        connection = sqlite3.connect(self.database.as_uri() + f"?mode={mode}", uri=True)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            if read_only:
                connection.execute("PRAGMA query_only = ON")
            _check_schema(connection)
            return connection
        except Exception:
            connection.close()
            raise

    def _load_activity_history(self, cancelled) -> dict:
        """
        Read the activity lists together without widening the workspace's reporting period.
        """
        accounts, securities, budget = self._models(reuse=True)
        settings = load_report_settings(self.config / "reports.yaml", accounts)
        with closing(self._connection(read_only=True)) as connection:
            connection.execute("BEGIN")
            journal = JournalRead(connection, accounts, securities)
            openings = load_opening_entry_ids(connection)
            project = _activity_projector(journal, accounts, budget, openings, reuse=True)
            activity = self._activity_history(
                connection, accounts, securities, budget, settings, journal, project, cancelled,
            )
        return {} if activity is None else {"activity": activity}

    def _activity_history(
        self, connection, accounts, securities, budget, settings, journal, project, cancelled,
    ) -> dict | None:
        """
        Build independent All rows with unrestricted dates, claims and feed conflicts.
        """
        if cancelled and cancelled():
            return None
        activity = journal_snapshot(
            connection, accounts, securities=securities, budget=budget, snapshot=journal,
        )
        if cancelled and cancelled():
            return None
        activity["bank_feed"] = {**journal.feed, "connection_error": self._bank_sync_error}
        _add_feed_sources(activity, activity["bank_feed"])
        activity["budget_reviews"] = _budget_review_items(None, journal, accounts, budget, project)
        _add_budget_statuses(activity, journal.entries, project, None)
        activity["investment_reviews_error"] = ""
        try:
            activity["investment_reviews"] = investment_review_items(
                connection, accounts, settings, None, entries=journal.entries,
            )
        except (ValueError, sqlite3.Error) as error:
            from aurum.gui.background import error_message
            activity["investment_reviews"] = []
            activity["investment_reviews_error"] = error_message(error)
        return None if cancelled and cancelled() else activity

    def _load_analysis(self, month: str, cancelled, inputs: dict | None = None) -> dict:
        """
        Use the visible refresh's inputs or take a fresh read when opening Analysis independently.
        """
        period = resolve_period((), month=month)
        stopped = {"message": "History loading stopped. Refresh to try again."}
        if cancelled():
            return stopped
        if inputs is None:
            accounts, securities, budget = self._models(reuse=True)
            settings = load_report_settings(self.config / "reports.yaml", accounts)
            with closing(self._connection(read_only=True)) as connection:
                connection.execute("BEGIN")
                entries = load_journal_entries(connection, accounts, securities=securities)
                if cancelled():
                    return stopped
                inputs = {
                    "entries": entries, "accounts": accounts, "securities": securities,
                    "settings": settings, "budget": budget,
                    "opening_entry_ids": load_opening_entry_ids(connection),
                    "quotes": load_market_history(connection, self.root, period.cutoff),
                }
        try:
            history = build_analysis_history(period=period, cancelled=cancelled, **inputs)
        except InterruptedError:
            return stopped
        if cancelled():
            return stopped
        # Price checks for this chart need the trade dates and units, including closed positions.
        trades = tuple(
            entry for entry in inputs["entries"] if entry.date <= period.cutoff
            and any(line.investment is not None for line in entry.lines)
        )
        return {
            "analysis": history, "month": month, "has_securities": bool(trades),
            "holdings": (trades, inputs["securities"]) if trades else None,
        }

    def _update_analysis_prices(
        self, month: str, start: date, progress, cancelled, holdings: tuple | None = None,
    ) -> dict:
        """
        Check coverage for the displayed history without holding SQLite open during provider requests.
        """
        period = resolve_period((), month=month)
        if holdings is None:
            accounts, securities, _ = self._models(reuse=True)
            with closing(self._connection(read_only=True)) as connection:
                connection.execute("BEGIN")
                entries = load_journal_entries(connection, accounts, securities=securities)
        else:
            entries, securities = holdings
        update = update_market_history(
            self.root, entries, securities, start, period.cutoff, progress=progress, cancelled=cancelled,
        )
        for warning in update.warnings:
            progress(warning)
        if update.cancelled or cancelled():
            return {"month": month, "message": "Price update stopped. Refresh to try again."}
        return self._load_analysis(month, cancelled) if update.updated else {"month": month}

    def _save_setup(self, payload: dict, cancelled) -> dict:
        """
        Validate changed provider symbols before atomically saving one frozen multi-file Setup draft.
        """
        documents, changes = payload["documents"], payload["changes"]
        prepared = validate_configuration_changes(documents, changes)
        checks = validate_security_symbols(
            documents["securities"].data, prepared["securities"], cancelled=cancelled,
        ) if "securities" in prepared else ()
        if cancelled():
            return {"cancelled": True, "message": "Setup save stopped; drafts were retained."}
        invalid = [check.model_dump(mode="json") for check in checks if check.status == "invalid"]
        if invalid:
            # New rows have no key in the form until a save succeeds. Keep their exact draft index.
            positions = {row["key"]: index for index, row in enumerate(prepared["securities"])}
            for issue in invalid:
                index = positions[issue["key"]]
                issue["draft_row"] = changes["securities"][index].get("key") or index
            return {"security_errors": invalid, "message": "Correct the security ticker before saving."}
        appearance = {}
        if "reports" in prepared:
            appearance = _workspace_appearance(ReportSettings.model_validate(prepared["reports"]))
        saved = save_configurations(documents, prepared)
        warnings = [f"{check.name}: {check.message}" for check in checks if check.status == "unverified"]
        return {
            "saved_setup": payload["submission"], "documents": saved, "warnings": warnings, **appearance,
            "message": "Settings saved without Yahoo verification." if warnings else "Settings saved.",
        }

    def _models(self, *, reuse: bool = False) -> tuple:
        """
        Share validated settings between display reads. Writes always reload saved definitions.
        """
        models = load_workspace_models(self.root, self._display_models if reuse else None)
        if reuse:
            self._display_models = models
        return models.accounts, models.securities, models.budget

    def _redbark(
        self, action: str, payload: dict, month: str, progress, cancelled, *, connection_locked: bool = False,
    ) -> dict:
        """
        Keep connection secrets and first-import validation in the worker, outside GUI result payloads.
        """
        from aurum.banking.credentials import bank_connection_lock, delete_key, get_key, save_key
        from aurum.banking.redbark import RedbarkCancelled, RedbarkClient
        from aurum.database.bank_feeds import feed_revision, feed_snapshot
        from aurum.workflows.bank_feeds import (
            disconnect_feed, preview_connection, resolve_feed_conflict, save_connection, sync_bank_feeds,
        )

        if action in {"redbark_enable", "redbark_disconnect"} and not connection_locked:
            with bank_connection_lock(self.root):
                return self._redbark(
                    action, payload, month, progress, cancelled, connection_locked=True,
                )

        configuration = (self.config / "accounts.yaml").read_bytes()
        accounts = load_accounts(self.config / "accounts.yaml", initialise_ids=False)
        def verify_configuration():
            """
            Reject an import if saved account definitions changed during networking or a Keychain prompt.
            """
            if (self.config / "accounts.yaml").read_bytes() != configuration:
                raise ValueError("Account settings changed during syncing. Refresh and sync again.")
        verify_configuration()
        if action == "redbark_check":
            key = str(payload.get("api_key") or "").strip() or get_key(self.root)
            if not key:
                raise ValueError("Enter your Redbark API key to check the connection.")
            with RedbarkClient(key, cancel=cancelled, progress=progress) as client:
                client.check_connection()
                if cancelled():
                    raise RedbarkCancelled("Connection check stopped. No transactions were imported.")
                if payload.get("setup") is False:
                    self._bank_sync_error = ""
                    return {"message": "Redbark connection checked.", "data": {"checked": True}}
                discovered = client.list_accounts()
            if cancelled():
                raise RedbarkCancelled("Connection check stopped. No transactions were imported.")
            with closing(self._connection(read_only=True)) as connection:
                latest = dict(connection.execute(
                    "SELECT account_id, MAX(date) FROM transactions "
                    "WHERE source_file NOT LIKE 'redbark:%' GROUP BY account_id"
                ))
                saved = feed_snapshot(connection, include_evidence=False)
            token = str(uuid4())
            self._bank_connections[token] = {
                "key": key, "accounts": discovered, "configuration": configuration,
                "feed_revision": saved["revision"],
            }
            handovers = {}
            for mapping in saved.get("mappings", []):
                account_id = mapping["account_id"]
                handovers[account_id] = min(
                    handovers.get(account_id, mapping["handover_date"]), mapping["handover_date"],
                )
            return {"message": "Redbark connection checked. Link your ANZ Plus accounts.", "data": {
                "connection_token": token, "accounts": discovered,
                "aurum_accounts": [
                    {"id": str(account.id), "key": account.key, "name": account.name,
                     "last_pdf_date": latest.get(str(account.id)),
                     "handover_date": handovers.get(str(account.id))}
                    for account in accounts.accounts.values()
                    if account.account_type.value == "asset" and account.bank_details is not None
                ],
                "suggested_handover": resolve_period([], month=month).start_date.isoformat(),
                "mappings": saved.get("mappings", []),
            }}
        if action == "redbark_enable":
            session = self._bank_connections.get(payload.get("connection_token"))
            if session is None or session["configuration"] != configuration:
                raise ValueError("Account settings changed or the connection expired. Check the connection again.")
            with (
                RedbarkClient(session["key"], cancel=cancelled, progress=progress) as client,
                closing(self._connection(read_only=True)) as connection,
            ):
                if feed_revision(connection) != session["feed_revision"]:
                    raise ValueError("Bank connection settings changed. Check the connection again.")
                preview = preview_connection(
                    connection, accounts, client, payload.get("mappings", []),
                    auto_sync=True,
                    cancelled=cancelled, progress=progress,
                )
                if preview["revision"] != session["feed_revision"]:
                    raise ValueError("Bank connection settings changed. Check the connection again.")
            if cancelled():
                raise RedbarkCancelled("Connection setup stopped. No transactions were imported.")
            verify_configuration()
            previous = get_key(self.root)
            save_key(self.root, session["key"])
            try:
                if cancelled():
                    raise ValueError("Connection setup stopped before saving.")
                with closing(self._connection()) as connection:
                    result = save_connection(
                        connection, accounts, preview, verify_configuration=verify_configuration,
                    )
            except Exception:
                if previous is None:
                    delete_key(self.root)
                else:
                    save_key(self.root, previous)
                raise
            self.release_bank_session(payload.get("connection_token"))
            self._bank_sync_error = ""
            return {"message": "Redbark connected. New transactions are ready to Process.", "data": result}
        if action == "redbark_sync":
            try:
                key = get_key(self.root)
                if not key:
                    raise ValueError("The Redbark key is unavailable. Reconnect in Setup → Accounts.")
            except (OSError, ValueError, RuntimeError) as error:
                self._bank_sync_error = str(error)
                raise
            self._bank_sync_error = ""
            with (
                RedbarkClient(key, cancel=cancelled, progress=progress) as client,
                closing(self._connection()) as connection,
            ):
                result = sync_bank_feeds(
                    connection, accounts, client, cancelled=cancelled, progress=progress,
                    verify_configuration=verify_configuration,
                )
            outcomes = result.get("results", [])
            added = sum(item.get("new_count", 0) for item in outcomes)
            failed = sum(item.get("status") == "failed" for item in outcomes)
            message = ("Sync stopped. " if result.get("cancelled") else "Sync finished. ")
            message += f"{added} new transaction(s)."
            if failed:
                message += f" {failed} account(s) could not sync; retry from Transactions."
            return {"message": message, "data": result}
        with closing(self._connection()) as connection:
            if action == "redbark_disconnect":
                if feed_revision(connection) != payload["revision"]:
                    raise ValueError("Bank connection settings changed. Refresh before disconnecting.")
                previous = get_key(self.root)
                if cancelled():
                    raise RedbarkCancelled("Disconnect stopped. The saved connection is unchanged.")
                delete_key(self.root)
                try:
                    if cancelled():
                        raise RedbarkCancelled("Disconnect stopped. The saved connection is unchanged.")
                    state = disconnect_feed(connection, payload["revision"])
                except Exception:
                    if previous is not None:
                        try:
                            save_key(self.root, previous)
                        except (OSError, RuntimeError, ValueError):
                            self._bank_sync_error = (
                                "Disconnect did not finish and the saved key could not be restored. "
                                "Reconnect Redbark in Setup → Accounts. Imported history is retained."
                            )
                            raise RuntimeError(self._bank_sync_error) from None
                    raise
                self._bank_connections.clear()
                self._bank_sync_error = ""
                return {"message": "Redbark disconnected. Imported history is retained.", "data": state}
            if action == "redbark_resolve":
                resolve_feed_conflict(
                    connection, payload["id"], payload["revision"], payload["action"],
                )
                return {"message": "Bank import review saved. Existing journal entries are unchanged."}
        raise ValueError("Unknown bank connection action.")

    def _chatgpt(self, action: str, payload: dict, progress, cancelled) -> dict:
        """
        Check sign-in or save an available model, releasing the credential lock before the user chooses.
        """
        progress("Checking ChatGPT access and available models…")
        with connect(
            force_sign_in=payload.get("force_sign_in", False), state_directory=self.data / "ai",
            progress=progress, cancelled=cancelled,
        ) as client:
            models = client.list_models()
            if cancelled():
                return {"message": "Connection check stopped; model selection is unchanged."}
            if not models:
                raise ValueError("Your ChatGPT account did not return available models.")
            if action == "save_model":
                selected = payload["model"]
                if selected not in {model["slug"] for model in models}:
                    raise ValueError("That model is unavailable. Check the connection and choose again.")
                client.select_model(selected)
            return {
                "message": "ChatGPT connection checked.",
                "data": {"models": models, "model": client.model},
            }

    def _process(self, connection, accounts, securities, budget, month, progress, cancelled) -> dict:
        """
        Process monthly accounting, then assess remaining accepted reviews without risking saved postings.
        """
        model = connection_status(self.data / "ai").get("model") or DEFAULT_MODEL
        client_factory = partial(
            connect, state_directory=self.data / "ai", progress=progress, cancelled=cancelled,
        )
        with ExitStack() as stack:
            get_client = journal_client(stack, client_factory, model, progress)
            counts = process_journal(
                connection, accounts, model=model, retry_errors=True,
                securities=securities, budget=budget, client_provider=get_client, progress=progress,
                period=resolve_period([], month=month), cancelled=cancelled,
                report_settings=load_report_settings(self.config / "reports.yaml", accounts),
            )
            warnings = []
            guidance_counts_complete = True
            counts.setdefault("guidance_assessed", 0)
            assess_guidance = not counts.get("stopped") and not cancelled()
            if assess_guidance:
                try:
                    learning = learn_from_reviews(
                        connection, accounts, model=model, retry_errors=True,
                        guidance_path=self.data / "ai" / "categorisation_guidelines.md",
                        client_provider=get_client, progress=progress, cancelled=cancelled, budget=budget,
                    )
                except Exception as error:
                    from aurum.gui.background import error_message
                    guidance_counts_complete = False
                    warnings.append(
                        "Accounting is saved. Guidance learning or its export could not finish: "
                        + error_message(error)
                    )
                else:
                    for key in (
                        "requests", "input_tokens", "output_tokens", "total_tokens", "guidance_assessed",
                    ):
                        counts[key] = counts.get(key, 0) + learning.get(key, 0)
                    counts["stopped"] = int(bool(counts.get("stopped") or learning.get("stopped")))
        if assess_guidance:
            try:
                states = {
                    item["review_action_id"]: item["status"] for item in load_guidance_assessments(connection)
                }
                eligible = list_guidance_cases(connection, accounts, retry_errors=True)
                failed = sum(states.get(case.id) in {"failed", "requesting"} for case in eligible)
                counts["guidance_failed"] = failed
                counts["guidance_pending"] = len(eligible) - failed
                if failed:
                    warnings.append(
                        f"{failed} accepted review guidance assessment(s) could not finish; "
                        "Process month will retry them. "
                        "Saved accounting is unchanged."
                    )
            except Exception as error:
                from aurum.gui.background import error_message
                warnings.append("Guidance status is unavailable: " + error_message(error))
        counts["stopped"] = int(bool(counts.get("stopped") or cancelled()))
        request_summary = (
            f"{counts['requests']} AI request(s)." if guidance_counts_complete else
            f"At least {counts['requests']} AI request(s); unfinished learning usage is unavailable."
        )
        return {
            "message": (
                ("Stopped. " if counts.get("stopped") else "") +
                f"{counts['entries_created']} bank events created; "
                f"{counts['reviews_applied']} reviews and {counts['manual_posted']} manuals applied. "
                + request_summary + (" " + " ".join(warnings) if warnings else "")
            ),
            "data": counts, "guidance_warnings": warnings,
            "guidance_counts_complete": guidance_counts_complete,
        }


# %% 2. Helpers ----------------------------------------------------------------------------------------------
def _workspace_appearance(settings: ReportSettings) -> dict:
    """
    Supply the desktop colours and the presentation fields used to display a published financial report.
    """
    return {
        "gui_theme": resolve_gui_theme(settings),
        "report_appearance": {
            "colour_scheme": settings.colour_scheme, "dark_mode": settings.dark_mode,
            "themes": settings.themes, "colours": settings.colours,
        },
    }


def _activity_projector(journal: JournalRead, accounts, budget, opening_ids, *, reuse: bool):
    """
    Reuse role lookups throughout the read. Only All needs every projection again for Journal statuses.
    """
    projector = BudgetProjector(accounts, budget)

    def project(identifier):
        """
        Classify one posted event against this read's saved opening identities.
        """
        return projector(journal.by_entry[identifier], opening=identifier in opening_ids)

    return cache(project) if reuse else project


def _budget_review_items(report, journal: JournalRead, accounts, budget, project) -> list[dict]:
    """
    Expose unresolved cash events through the cutoff without manufacturing saved questions.
    """
    definitions = {account.id: account for account in accounts.accounts.values()}
    names = {identifier: account.name for identifier, account in definitions.items()}
    result = []
    issues = list(report.issues) if report else []
    for entry in journal.entries:
        if report is None or entry.date < report.start_date:
            issues.extend(project(entry.id).issues)
    for issue in issues:
        entry = journal.by_entry.get(issue.entry_id)
        if entry is None:
            continue
        card = {
            "journal_entry_id": str(entry.id), "date": entry.date.isoformat(), "status": "posted",
            "description": next((line.description for line in entry.lines if line.description), ""),
            "source_transactions": [str(line.transaction_id) for line in entry.lines if line.transaction_id],
            "postings": [{**line.model_dump(mode="json", exclude_none=True),
                          "account": names[line.account_id]} for line in entry.lines],
        }
        result.append({
            **card, "issue_code": issue.code, "question": issue.message, "journal_entry": card,
            "setup_section": "accounts" if issue.code == "liability_category" else None,
            "account_key": next((
                definitions[line.account_id].key for line in entry.lines
                if definitions[line.account_id].account_type == AccountType.LIABILITY
                and definitions[line.account_id].key not in budget.liability_categories
            ), None) if issue.code == "liability_category" else None,
            "amount": format(sum((line.debit for line in entry.lines), Decimal(0)), ".2f"),
        })
    return result


def _add_budget_statuses(snapshot: dict, entries, project, cutoff: date | None) -> None:
    """
    Classify Journal rows directly from complete events without rebuilding monthly impact previews.

    Targets and retired exclusions do not determine inclusion. Internal Cash transfers receive a descriptive
    status while their zero contribution preserves the report's existing residual Savings calculation.
    """
    by_id = {str(entry.id): entry for entry in entries}
    for record in snapshot.get("entries", ()):
        identifier = str(record.get("journal_entry_id") or "")
        entry = by_id.get(identifier)
        record["budget_status"] = "Unavailable"
        record["budget_tooltip"] = "Refresh to load this entry's budget classification."
        if entry is None:
            continue
        if cutoff is not None and entry.date > cutoff:
            record["budget_status"] = "After cutoff"
            record["budget_tooltip"] = f"Accounting date is after {cutoff.isoformat()}."
            continue
        try:
            projection = project(entry.id)
        except ValueError as error:
            record["budget_tooltip"] = str(error)
            continue
        if projection.issues:
            record["budget_status"] = "Needs review"
            record["budget_tooltip"] = "\n".join(issue.message for issue in projection.issues)
        elif projection.reason == "Cash transfer":
            record["budget_status"] = "Savings transfer"
            record["budget_tooltip"] = "Transfer between Cash accounts; budget totals are unchanged."
        elif projection.rows:
            record["budget_status"] = "Included"
            categories = dict.fromkeys(row.name for row in projection.rows if not row.residual)
            record["budget_tooltip"] = " · ".join(categories) or projection.reason
        else:
            record["budget_status"] = "Excluded"
            record["budget_tooltip"] = (
                "Opening balance" if projection.reason == "Opening position" else projection.reason
            )


def _add_feed_sources(snapshot: dict, feed: dict) -> None:
    """
    Attach readable API provenance without replacing immutable bank wording or source identities.
    """
    provenance = feed.get("provenance", {})
    for collection in ("transactions", "reviews"):
        for record in snapshot.get(collection, []):
            evidence = provenance.get(str(record.get("transaction_id")))
            if evidence:
                record["bank_source"] = evidence
                if str(record.get("source_file") or "").casefold().startswith("redbark:"):
                    record["source_label"] = evidence.get("source_label") or "Redbark · ANZ Plus"
                else:
                    record.pop("source_label", None)


def _feed_completion(snapshot: dict, period) -> None:
    """
    Combine successful feed checks with PDF completion without certifying live bank freshness.
    """
    feed = snapshot.get("bank_feed", {})
    by_account = {}
    for item in feed.get("mappings", []):
        if str(item.get("handover_date", "")) <= period.cutoff.isoformat():
            previous = by_account.get(item["account_id"], {})
            if item.get("enabled") or not previous.get("enabled"):
                by_account[item["account_id"]] = item
    mappings = list(by_account.values())
    if not mappings:
        return
    visible_conflicts = feed.get("review_conflicts", feed.get("conflicts", []))
    conflicted = {item["external_account_id"] for item in feed.get("conflicts", [])}
    incomplete = [
        item for item in mappings if (item.get("error") and not (
            item["external_account_id"] in conflicted
            and "import conflict" in str(item["error"])
        )) or not item.get("last_success")
        or str(item.get("checked_through") or "") < period.cutoff.isoformat()
    ]
    conflicts = visible_conflicts
    disconnected = not feed.get("configured") and period.is_partial
    if incomplete or conflicts or disconnected or feed.get("connection_error"):
        snapshot["statement_completion"] = {
            "pending": True, "status": "feed_attention",
            "message": "Resolve bank import conflicts in Review." if conflicts else
            "Reconnect Redbark in Setup → Accounts to check this month's bank activity." if disconnected else
            "Sync your bank accounts in Transactions. A complete bank check is still needed.",
        }
    elif not snapshot.get("statement_completion", {}).get("pending") and period.is_partial:
        snapshot["statement_completion"] = {
            "pending": True, "status": "feed_current",
            "message": "Your saved bank activity is up to date with the last successful sync. "
                       "More transactions may arrive during the month.",
        }
