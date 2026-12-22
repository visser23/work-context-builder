"""Background daemon: scheduled sync, MCP request housekeeping, Telegram commands.

Designed to run as a persistent background service managed by
launchd (macOS), systemd (Linux), or Task Scheduler (Windows).

On each loop iteration:
  1. Check if a sync is due (stalest source older than ``schedule.interval_hours``,
     inside ``schedule.active_hours`` if configured)
  2. Check the output folder still holds what the index says (repair sync if not)
  3. Service the MCP workspace: raise due requests, announce them, optionally launch a
     headless agent, and ingest answers as soon as they arrive
  4. Poll Telegram for inbound commands (/sync, /status, /mcp, /help)
  5. Sleep and repeat
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from workctx.config import ProjectConfig, load_config
from workctx.drift import drift_report, retention_cutoffs
from workctx.logging_config import generate_run_id, setup_logging
from workctx.state import StateDB

logger = logging.getLogger(__name__)

SYNC_INTERVAL_HOURS = 24  # default; the live value is ``config.schedule.interval_hours``
POLL_INTERVAL_SECONDS = 10
LOOP_SLEEP_SECONDS = 30
COOKIE_KEEPALIVE_HOURS = 4
DRIFT_CHECK_HOURS = 6
NOTIFICATION_DEDUP_HOURS = 6
MIN_RETRY_DELAY_MINUTES = 30
MAX_RETRY_DELAY_MINUTES = 6 * 60


def retry_delay(consecutive_failures: int) -> int:
    """Minutes to wait before the next automatic attempt.

    30 min after the first failure, then doubling (60, 120, ...) up to 6 h, so a source that
    is persistently broken (expired login, outage) is not re-run, and its output re-synced,
    every half hour.
    """
    exponent = max(0, consecutive_failures - 1)
    return min(MIN_RETRY_DELAY_MINUTES << exponent, MAX_RETRY_DELAY_MINUTES)


def _login_recovery_command(config_path: str, source_name: str) -> str:
    """Return the best login command for Telegram recovery messages.

    Prefers the ``workctx-relogin`` wrapper (works without cloud storage)
    over the raw ``uv run`` command that requires the project directory.
    """
    wrapper = Path.home() / ".local" / "bin" / "workctx-relogin"
    if wrapper.exists():
        return f"workctx-relogin --source {source_name}"
    return f"cd {Path(config_path).parent} && uv run workctx auth relogin --source {source_name}"


def _first_line(text: str, limit: int = 200) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else f"{line[: limit - 3]}..."


class Daemon:
    """Main daemon loop for Work Context Mirror."""

    def __init__(self, config: ProjectConfig, config_path: str) -> None:
        self.config = config
        self.config_path = config_path
        self._running = False
        self._syncing = False
        self._sync_lock = threading.Lock()
        self._last_sync_attempt: datetime | None = None
        self._consecutive_failures = 0
        self._last_cookie_keepalive: datetime | None = None
        self._last_drift_check: datetime | None = None
        self._notified_messages: dict[str, datetime] = {}
        self._mcp_announced: set[tuple[str, str, str]] = set()
        self._mcp_ingest_tried: set[tuple[str, str, str]] = set()
        self._mcp_failed_announced: set[tuple[str, str, str]] = set()
        self._mcp_failures_seeded = False
        self._mcp_agent_last: dict[str, datetime] = {}
        self._mcp_agent_threads: dict[str, threading.Thread] = {}

    def run(self) -> None:
        """Run the daemon loop until SIGTERM/SIGINT."""
        self._running = True
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        logger.info("Daemon started for project '%s'", self.config.project.name)
        self._notify(
            f"Work Context Mirror daemon started\nProject: {self.config.project.name}",
            force=True,
        )

        tg_poller = None
        if self.config.notifications.telegram.enabled:
            tg_poller = TelegramPoller(self.config, self)
            tg_poller.start()

        try:
            while self._running:
                self._check_and_sync()
                self._check_drift()
                self._check_mcp()
                self._check_cookie_keepalive()
                time.sleep(LOOP_SLEEP_SECONDS)
        finally:
            if tg_poller:
                tg_poller.stop()
            logger.info("Daemon stopped")

    def trigger_sync(
        self,
        *,
        full: bool = False,
        source: str = "schedule",
        only_sources: frozenset[str] | None = None,
    ) -> str:
        """Trigger a sync run. Returns a status message."""
        with self._sync_lock:
            if self._syncing:
                return "Sync already in progress."
            self._syncing = True

        try:
            return self._do_sync(full=full, source=source, only_sources=only_sources)
        finally:
            self._syncing = False

    def get_status(self) -> str:
        """Return a human-readable status string."""
        lines = [
            f"Project: {self.config.project.name}",
            f"Syncing: {'yes' if self._syncing else 'no'}",
        ]

        try:
            db = StateDB(self.config.state_dir / "state.sqlite")
            for name in self.config.all_source_names():
                cp = db.get_checkpoint(name)
                count = db.count_objects(name)
                last = (
                    cp.last_success.strftime("%d %b %H:%M") if cp and cp.last_success else "never"
                )
                lines.append(f"  {name}: {count:,} objects, last sync {last}")
            db.close()
        except Exception as e:
            lines.append(f"  DB error: {e}")

        return "\n".join(lines)

    def _check_and_sync(self) -> None:
        """Check if a routine sync is due and run if needed.

        Triggers when the *stalest* source exceeds ``schedule.interval_hours`` (24 h
        divided by ``syncs_per_day``, or the active window divided by it), or when any
        source has never been synced. Routine syncs only start inside
        ``schedule.active_hours``; the very first sync of a source does not wait for it.
        """
        if self._syncing:
            return

        try:
            db = StateDB(self.config.state_dir / "state.sqlite")
            oldest_success: datetime | None = None

            for name in self.config.all_source_names():
                cp = db.get_checkpoint(name)
                if not cp or not cp.last_success:
                    oldest_success = None
                    break
                if oldest_success is None or cp.last_success < oldest_success:
                    oldest_success = cp.last_success
            db.close()
        except Exception:
            oldest_success = None

        now = datetime.now(UTC)

        schedule = self.config.schedule
        if oldest_success:
            hours_since = (now - oldest_success).total_seconds() / 3600
            if hours_since < schedule.interval_hours:
                return
            if not schedule.in_active_hours(datetime.now()):
                return

        if self._last_sync_attempt:
            mins_since_attempt = (now - self._last_sync_attempt).total_seconds() / 60
            if mins_since_attempt < retry_delay(self._consecutive_failures):
                return

        logger.info("Scheduled sync is due (every %.1f h) — triggering", schedule.interval_hours)
        self.trigger_sync(source="schedule-check")

    # ── MCP bridge ────────────────────────────────────────────────

    def _check_mcp(self) -> None:
        """Service the MCP workspace; never lets a problem here stop the daemon loop."""
        if not self.config.sources.mcp:
            return
        try:
            self._service_mcp()
        except Exception:
            logger.warning("MCP housekeeping failed", exc_info=True)

    def _service_mcp(self) -> None:
        """Raise due requests, announce them, launch agents, ingest fresh answers."""
        from workctx.mcp.workspace import McpWorkspace

        ws = McpWorkspace(self.config, self.config_path)
        if not self._mcp_failures_seeded:
            # Failures that predate this daemon run are old news; only report new ones.
            self._mcp_failures_seeded = True
            self._mcp_failed_announced.update(k for k, _ in self._failed_mcp_records(ws))
        ws.tick()
        self._announce_mcp_failures(ws)

        waiting: dict[str, list[Any]] = {}
        for src, _req, rec in ws.pending():
            waiting.setdefault(src.name, []).append(rec)

        unannounced: list[str] = []
        for src in ws.sources():
            for rec in waiting.get(src.name, []):
                key = (src.name, rec.request_id, rec.nonce)
                if key in self._mcp_announced:
                    continue
                self._mcp_announced.add(key)
                if src.agent is None:
                    unannounced.append(f"{src.name}/{rec.request_id}")
        if unannounced:
            self._notify(
                f"MCP requests waiting: {', '.join(unannounced)}\n"
                f"Ask your agent to follow {ws.guide_file}\n"
                f"or run: {ws.cli('requests')}"
            )

        for src in ws.sources():
            if src.agent is not None and waiting.get(src.name):
                self._maybe_launch_agent(ws, src, waiting[src.name])

        self._ingest_fresh_mcp_answers(ws)

    @staticmethod
    def _failed_mcp_records(ws: Any) -> list[tuple[tuple[str, str, str], Any]]:
        """Every currently-failed request, keyed by (source, request, settled-at)."""
        from workctx.mcp.protocol import RequestStatus

        out = []
        for src in ws.sources():
            for req in src.requests:
                rec = ws.load_record(src, req.id)
                if rec is not None and rec.status is RequestStatus.FAILED:
                    stamp = rec.settled_at.isoformat() if rec.settled_at else rec.nonce
                    out.append(((src.name, req.id, stamp), rec))
        return out

    def _announce_mcp_failures(self, ws: Any) -> None:
        """Tell the user about failed requests — whoever settled them (agent CLI or daemon)."""
        for key, rec in self._failed_mcp_records(ws):
            if key in self._mcp_failed_announced:
                continue
            self._mcp_failed_announced.add(key)
            self._notify(
                f"MCP request failed: {key[0]}/{key[1]}\n"
                f"Reason: {rec.error or 'no reason given'}\n"
                "It will be raised again after the source's retry_hours."
            )

    def _maybe_launch_agent(self, ws: Any, src: Any, recs: list[Any]) -> None:
        thread = self._mcp_agent_threads.get(src.name)
        if thread is not None and thread.is_alive():
            return
        now = datetime.now(UTC)
        last = self._mcp_agent_last.get(src.name)
        if last and (now - last).total_seconds() < src.agent.min_interval_minutes * 60:
            return
        self._mcp_agent_last[src.name] = now
        thread = threading.Thread(
            target=self._run_mcp_agent,
            args=(ws, src, recs),
            name=f"mcp-agent-{src.name}",
            daemon=True,
        )
        self._mcp_agent_threads[src.name] = thread
        thread.start()

    def _run_mcp_agent(self, ws: Any, src: Any, recs: list[Any]) -> None:
        from workctx.mcp.protocol import RequestStatus
        from workctx.mcp.runner import run_agent

        outcome = run_agent(ws, src, recs, log_dir=self.config.state_dir / "logs")
        still_open = [
            r.request_id
            for r in recs
            if (cur := ws.load_record(src, r.request_id)) and cur.status is RequestStatus.PENDING
        ]
        if not outcome.ok:
            self._notify(
                f"MCP agent failed for {src.name}\n{outcome.detail}\n"
                f"Log: {outcome.log_path or 'n/a'}"
            )
        elif still_open:
            self._notify(
                f"MCP agent for {src.name} finished but left request(s) unanswered: "
                f"{', '.join(still_open)}\nLog: {outcome.log_path or 'n/a'}"
            )
        else:
            logger.info("MCP agent for %s completed its requests", src.name)

    def _ingest_fresh_mcp_answers(self, ws: Any) -> None:
        """Sync just the MCP sources whose agent delivered documents since their last sync."""
        from workctx.mcp.protocol import RequestStatus

        if self._syncing:
            return
        names: set[str] = set()
        keys: list[tuple[str, str, str]] = []
        db = StateDB(self.config.state_dir / "state.sqlite")
        try:
            for src in ws.sources():
                cp = db.get_checkpoint(src.name)
                last = cp.last_success if cp else None
                for req in src.requests:
                    rec = ws.load_record(src, req.id)
                    if (
                        rec is None
                        or rec.status is not RequestStatus.FULFILLED
                        or rec.result_status != "complete"
                        or rec.settled_at is None
                        or (last is not None and rec.settled_at <= last)
                    ):
                        continue
                    key = (src.name, req.id, rec.settled_at.isoformat())
                    if key not in self._mcp_ingest_tried:
                        names.add(src.name)
                        keys.append(key)
        finally:
            db.close()
        if not names:
            return
        self._mcp_ingest_tried.update(keys)
        logger.info("MCP answer(s) received for %s — ingesting", ", ".join(sorted(names)))
        self.trigger_sync(source="mcp-answer", only_sources=frozenset(names))

    def get_mcp_status(self) -> str:
        """Human-readable MCP summary (Telegram ``/mcp``)."""
        if not self.config.sources.mcp:
            return "No MCP sources configured."
        from workctx.mcp.workspace import McpWorkspace

        rows = McpWorkspace(self.config, self.config_path).status_rows()
        lines = []
        for row in rows:
            when = row.settled_at.strftime("%d %b %H:%M") if row.settled_at else "never"
            lines.append(
                f"  {row.source}/{row.request_id}: {row.state} (last answer {when}, "
                f"{row.documents} docs)"
            )
        return "MCP requests:\n" + "\n".join(lines)

    def _check_drift(self) -> None:
        """Start a repair sync when indexed files are missing from the output folder.

        The state DB lives outside the (cloud-synced) output folder, so a folder reset or a
        bulk delete leaves it claiming files that no longer exist, and incremental syncs
        never rebuild them. Checked at start-up and every few hours; the sync itself marks
        and re-fetches the missing documents (see ``workctx.drift``).
        """
        if self._syncing:
            return
        now = datetime.now(UTC)
        if self._last_drift_check:
            hours = (now - self._last_drift_check).total_seconds() / 3600
            if hours < DRIFT_CHECK_HOURS:
                return
        self._last_drift_check = now

        try:
            db = StateDB(self.config.state_dir / "state.sqlite")
            try:
                report = drift_report(
                    db, self.config.output_root_path, retention_cutoffs(self.config)
                )
            finally:
                db.close()
        except Exception:
            logger.warning("Drift check failed; will try again later", exc_info=True)
            return

        missing = sum(m for _, m in report.values())
        if not missing:
            return
        if self._last_sync_attempt:
            mins = (now - self._last_sync_attempt).total_seconds() / 60
            if mins < retry_delay(self._consecutive_failures):
                return
        logger.warning(
            "%d indexed file(s) are missing from the output folder — starting a repair sync",
            missing,
        )
        self.trigger_sync(source="drift-repair")

    def _check_cookie_keepalive(self) -> None:
        """Check SharePoint session cookie validity periodically."""
        browser_sources = [sp for sp in self.config.sources.sharepoint if sp.mode == "browser"]
        if not browser_sources:
            return

        now = datetime.now(UTC)
        if self._last_cookie_keepalive:
            hours = (now - self._last_cookie_keepalive).total_seconds() / 3600
            if hours < COOKIE_KEEPALIVE_HOURS:
                return

        from workctx.auth.sharepoint import (
            SessionExpiredError,
            http_keepalive,
            keepalive_and_extract,
            load_cookie_blob,
        )

        self._last_cookie_keepalive = now

        for sp in browser_sources:
            secret_ref = sp.auth.secret_ref if sp.auth else None
            if not secret_ref:
                continue

            blob = load_cookie_blob(secret_ref)
            if not blob:
                logger.warning("No stored cookies for %s — skipping keepalive", sp.name)
                continue

            site_url = blob["site_url"]
            cookies = blob["cookies"]

            if http_keepalive(site_url, cookies):
                logger.debug("Cookie keepalive OK for %s", sp.name)
                continue

            # SharePoint invalidates sessions server-side after a few hours, but the
            # browser profile can usually re-authenticate silently. Try that first;
            # only bother the user if a human is genuinely needed.
            logger.info("Stored cookies for %s rejected — attempting headless refresh", sp.name)
            try:
                keepalive_and_extract(site_url, sp.name, secret_ref)
                logger.info("Headless refresh recovered SharePoint session for %s", sp.name)
                continue
            except SessionExpiredError as e:
                headline = f"SharePoint session expired for '{sp.name}'."
                reason = str(e).splitlines()[0]
            except Exception as e:
                logger.warning("Headless refresh crashed for %s: %s", sp.name, e, exc_info=True)
                # SharePoint did reject the stored cookies, but the refresh itself broke —
                # say so rather than claiming the login is gone for good.
                headline = f"SharePoint session refresh crashed for '{sp.name}'."
                reason = f"{type(e).__name__}: {e}"

            login_cmd = _login_recovery_command(self.config_path, sp.name)
            msg = (
                f"{headline}\n"
                f"Automatic refresh failed ({reason}).\n"
                f"Re-login to capture fresh cookies:\n"
                f"{login_cmd}"
            )
            logger.warning(msg)
            self._notify(msg)

    def _do_sync(
        self,
        *,
        full: bool = False,
        source: str = "schedule",
        only_sources: frozenset[str] | None = None,
    ) -> str:
        """Execute a sync and return a result summary."""
        from workctx.sync import run_sync

        self._last_sync_attempt = datetime.now(UTC)
        run_id = generate_run_id()
        setup_logging(self.config.state_dir, run_id, verbose=False)

        logger.info("Sync started (run=%s, source=%s, full=%s)", run_id, source, full)

        try:
            result = run_sync(
                self.config,
                run_id=run_id,
                full=full,
                quiet=True,
                only_sources=only_sources,
            )
        except Exception as e:
            msg = f"Sync failed: {e}"
            logger.error(msg, exc_info=True)
            self._consecutive_failures += 1
            self._notify(f"Sync FAILED\nRun: {run_id}\nError: {e}")
            return msg

        overall = result.aggregate_status()
        parts = []
        for sr in result.source_results:
            line = (
                f"  {sr.source_name}: {sr.status.value} "
                f"(+{sr.objects_added} ~{sr.objects_updated} "
                f"-{sr.objects_deleted} !{sr.objects_failed})"
            )
            if sr.status.value != "healthy" and sr.errors:
                # Say *why*: a connection reset or a locked database is not an expired
                # login, and the alert must not make it look like one.
                line += f"\n    cause: {_first_line(sr.errors[0])}"
            parts.append(line)

        summary = "\n".join(parts)
        msg = f"Sync {overall.value}\nRun: {run_id}\n{summary}"
        logger.info("Sync completed: %s", overall.value)

        if overall.value != "healthy":
            self._consecutive_failures += 1
            logger.info(
                "Run not healthy (%d in a row); next automatic retry in >= %d min",
                self._consecutive_failures,
                retry_delay(self._consecutive_failures),
            )
            self._notify(msg)
        else:
            self._consecutive_failures = 0
            logger.info("Sync healthy — no notification needed")

        return msg

    def _notify(self, message: str, *, force: bool = False) -> None:
        """Send a notification via configured channels.

        Deduplicates identical messages within NOTIFICATION_DEDUP_HOURS to
        prevent notification spam (e.g. repeated SharePoint cookie failures).
        Pass force=True to bypass deduplication (e.g. for startup messages).
        """
        from workctx.notifications import NotificationDispatcher

        now = datetime.now(UTC)

        if not force:
            # Deduplicate: extract a stable key from the first line
            dedup_key = message.split("\n")[0]
            last_sent = self._notified_messages.get(dedup_key)
            if last_sent:
                hours = (now - last_sent).total_seconds() / 3600
                if hours < NOTIFICATION_DEDUP_HOURS:
                    logger.debug(
                        "Notification suppressed (sent %.1fh ago): %s",
                        hours,
                        dedup_key,
                    )
                    return
            self._notified_messages[dedup_key] = now

        try:
            dispatcher = NotificationDispatcher(self.config)
            dispatcher._dispatch(message)
        except Exception:
            logger.error("Notification failed", exc_info=True)

    def _handle_signal(self, signum: int, _frame: object) -> None:
        logger.info("Received signal %d, shutting down", signum)
        self._running = False


class TelegramPoller:
    """Polls Telegram getUpdates for inbound commands in a background thread."""

    def __init__(self, config: ProjectConfig, daemon: Daemon) -> None:
        self.config = config
        self.daemon = daemon
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_update_id = 0

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        logger.info("Telegram command poller started")

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=15)

    def _poll_loop(self) -> None:
        import httpx

        from workctx.secrets import get_secret

        tg = self.config.notifications.telegram
        bot_token = get_secret(tg.bot_token_ref or "")
        chat_id = get_secret(tg.chat_id_ref or "")

        if not bot_token or not chat_id:
            logger.warning("Telegram not configured — poller exiting")
            return

        while self._running:
            try:
                resp = httpx.get(
                    f"https://api.telegram.org/bot{bot_token}/getUpdates",
                    params={
                        "offset": self._last_update_id + 1,
                        "timeout": POLL_INTERVAL_SECONDS,
                        "allowed_updates": '["message"]',
                    },
                    timeout=POLL_INTERVAL_SECONDS + 5,
                )
                if resp.status_code != 200:
                    logger.warning("Telegram getUpdates: HTTP %d", resp.status_code)
                    time.sleep(POLL_INTERVAL_SECONDS)
                    continue

                data = resp.json()
                for update in data.get("result", []):
                    self._last_update_id = update["update_id"]
                    self._handle_update(update, bot_token, chat_id)

            except Exception:
                logger.debug("Telegram poll error", exc_info=True)
                time.sleep(POLL_INTERVAL_SECONDS)

    def _handle_update(self, update: dict, bot_token: str, chat_id: str) -> None:
        msg = update.get("message", {})
        text = (msg.get("text") or "").strip().lower()
        from_chat = str(msg.get("chat", {}).get("id", ""))

        if from_chat != chat_id:
            return

        if text == "/sync":
            self._reply(bot_token, chat_id, "Starting sync...")
            result = self.daemon.trigger_sync(source="telegram")
            self._reply(bot_token, chat_id, result)

        elif text == "/syncfull":
            self._reply(bot_token, chat_id, "Starting full sync...")
            result = self.daemon.trigger_sync(full=True, source="telegram")
            self._reply(bot_token, chat_id, result)

        elif text == "/status":
            status = self.daemon.get_status()
            self._reply(bot_token, chat_id, status)

        elif text == "/mcp":
            self._reply(bot_token, chat_id, self.daemon.get_mcp_status())

        elif text in ("/help", "/start"):
            self._reply(
                bot_token,
                chat_id,
                "Work Context Mirror commands:\n"
                "/sync — trigger incremental sync\n"
                "/syncfull — trigger full sync\n"
                "/status — show sync status\n"
                "/mcp — show MCP request status\n"
                "/help — this message",
            )

    def _reply(self, bot_token: str, chat_id: str, text: str) -> None:
        import httpx

        try:
            httpx.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=15.0,
            )
        except Exception:
            logger.debug("Telegram reply failed", exc_info=True)


def run_daemon(config_path: str) -> None:
    """Entry point: load config and start the daemon loop."""
    config = load_config(config_path)
    config.state_dir.mkdir(parents=True, exist_ok=True)

    run_id = generate_run_id()
    setup_logging(config.state_dir, run_id, verbose=False)

    daemon = Daemon(config, config_path)
    daemon.run()
