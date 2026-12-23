"""Configuration and environment validation."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from rich.console import Console

from workctx.config import load_config
from workctx.secrets import get_secret

logger = logging.getLogger(__name__)
console = Console()


def run_doctor(config_path: Path, *, verbose: bool = False) -> bool:
    """Validate configuration and environment. Returns True if all checks pass."""
    checks_passed = 0
    checks_failed = 0
    checks_warned = 0

    def ok(msg: str) -> None:
        nonlocal checks_passed
        console.print(f"  [green]✓[/green] {msg}")
        checks_passed += 1

    def fail(msg: str) -> None:
        nonlocal checks_failed
        console.print(f"  [red]✗[/red] {msg}")
        checks_failed += 1

    def warn(msg: str) -> None:
        nonlocal checks_warned
        console.print(f"  [yellow]![/yellow] {msg}")
        checks_warned += 1

    console.print("[bold]Work Context Mirror — Doctor[/bold]")
    console.print()

    console.print("[bold]Configuration[/bold]")
    try:
        config = load_config(config_path)
        ok(f"Config loaded: {config_path}")
    except Exception as e:
        fail(f"Config load failed: {e}")
        console.print(f"\n[red]{checks_failed} failed[/red]")
        return False

    console.print()
    console.print("[bold]Project[/bold]")
    ok(f"ID: {config.project.id}")
    ok(f"Name: {config.project.name}")

    console.print()
    console.print("[bold]Output Directory[/bold]")
    output = config.output_root_path
    if output.exists():
        ok(f"Exists: {output}")
        if output.is_dir():
            ok("Is a directory")
        else:
            fail("Not a directory")
    else:
        warn(f"Does not exist (will be created): {output}")

    console.print()
    console.print("[bold]State Directory[/bold]")
    state_dir = config.state_dir
    if state_dir.exists():
        ok(f"Exists: {state_dir}")
    else:
        warn(f"Does not exist (will be created): {state_dir}")

    console.print()
    console.print("[bold]SQLite[/bold]")
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE test_fts USING fts5(content)")
        conn.close()
        ok("SQLite FTS5 available")
    except Exception as e:
        fail(f"SQLite FTS5 not available: {e}")

    console.print()
    console.print("[bold]Document Converters[/bold]")
    try:
        from markitdown import MarkItDown  # noqa: F401

        ok("MarkItDown available")
    except ImportError:
        fail("MarkItDown not installed (pip install markitdown)")

    try:
        import pymupdf4llm  # noqa: F401

        ok("PyMuPDF4LLM available")
    except ImportError:
        warn("PyMuPDF4LLM not installed (pip install pymupdf4llm) — PDF conversion unavailable")

    try:
        from docling.document_converter import DocumentConverter  # noqa: F401

        ok("Docling available (optional fallback)")
    except ImportError:
        if verbose:
            warn("Docling not installed (optional)")

    console.print()
    console.print("[bold]Sources[/bold]")

    for sp in config.sources.sharepoint:
        console.print(f"\n  SharePoint: {sp.name}")
        if sp.mode == "onedrive_local":
            if sp.local_path:
                local = Path(sp.local_path)
                if local.exists() and local.is_dir():
                    file_count = sum(1 for _ in local.rglob("*") if _.is_file())
                    ok(f"Local path exists: {local} ({file_count} files)")
                elif local.exists():
                    fail(f"Local path is not a directory: {local}")
                else:
                    fail(f"Local path does not exist: {local}")
            else:
                fail("local_path not configured")
        elif sp.mode == "browser":
            ok(f"Site URL: {sp.site_url}")
            ok(f"Doc library: {sp.doc_library}")
            _check_sharepoint_browser(sp, ok, fail, warn)
        else:
            warn(f"Mode '{sp.mode}' — advanced configuration")

    for jira in config.sources.jira:
        console.print(f"\n  Jira: {jira.name}")
        ok(f"Base URL: {jira.base_url}")
        ok(f"Projects: {', '.join(jira.projects)}")

        if jira.auth.secret_ref:
            secret = get_secret(jira.auth.secret_ref)
            if secret:
                ok(f"API token found for {jira.auth.secret_ref}")
                _check_jira_connection(jira, secret, ok, fail, warn)
            else:
                fail(
                    f"No API token for {jira.auth.secret_ref}. "
                    f"Run: uv run workctx auth set {jira.auth.secret_ref}"
                )

    for conf in config.sources.confluence:
        console.print(f"\n  Confluence: {conf.name}")
        ok(f"Base URL: {conf.base_url}")
        ok(f"Spaces: {', '.join(conf.spaces)}")

        if conf.auth.secret_ref:
            secret = get_secret(conf.auth.secret_ref)
            if secret:
                ok(f"API token found for {conf.auth.secret_ref}")
                _check_confluence_connection(conf, secret, ok, fail, warn)
            else:
                fail(
                    f"No API token for {conf.auth.secret_ref}. "
                    f"Run: uv run workctx auth set {conf.auth.secret_ref}"
                )

    for tx in config.sources.transcripts:
        console.print(f"\n  Teams transcripts: {tx.name}")
        _check_transcripts(config, tx, ok, fail, warn)

    for mail in config.sources.mail:
        console.print(f"\n  Email: {mail.name}")
        _check_outlook(config, mail, "mail", ok, fail, warn)
    for cal in config.sources.calendar:
        console.print(f"\n  Calendar: {cal.name}")
        _check_outlook(config, cal, "calendar", ok, fail, warn)
    for slack in config.sources.slack:
        console.print(f"\n  Slack: {slack.name}")
        _check_slack(config, slack, ok, fail, warn)

    for teams in config.sources.teams_chat:
        console.print(f"\n  Teams chats: {teams.name}")
        _check_teams(config, teams, ok, fail, warn)

    for figma in config.sources.figma:
        console.print(f"\n  Figma: {figma.name}")
        _check_figma(figma, ok, fail, warn)

    if config.sources.mcp:
        console.print()
        console.print("[bold]MCP sources[/bold]")
        _check_mcp_sources(config, config_path, ok, fail, warn)

    console.print()
    console.print("[bold]Notifications[/bold]")
    if config.notifications.telegram.enabled:
        tg = config.notifications.telegram
        bot_token = get_secret(tg.bot_token_ref or "") if tg.bot_token_ref else None
        chat_id = get_secret(tg.chat_id_ref or "") if tg.chat_id_ref else None
        if bot_token and chat_id:
            ok("Telegram configured")
        else:
            if not bot_token:
                fail(f"Telegram bot token missing: {tg.bot_token_ref}")
            if not chat_id:
                fail(f"Telegram chat ID missing: {tg.chat_id_ref}")
    else:
        warn("Telegram notifications disabled")

    if config.notifications.macos.enabled:
        ok("macOS notifications enabled")

    console.print()
    console.print("[bold]Sync frequency[/bold]")
    _check_schedule(config, ok, warn)

    console.print()
    console.print("[bold]Scheduler[/bold]")
    from workctx.scheduler import get_schedule_status

    sched = get_schedule_status(config)
    if sched["installed"]:
        ok(f"Schedule installed: {sched.get('time', 'unknown')}")
        if sched.get("loaded"):
            ok("Schedule loaded in launchd")
        else:
            warn("Schedule file exists but may not be loaded")
    else:
        warn("No schedule installed. Run: workctx install-schedule")

    console.print()
    console.print("[bold]Summary[/bold]")
    if checks_failed == 0:
        console.print(f"  [green]{checks_passed} passed[/green], {checks_warned} warnings")
    else:
        console.print(
            f"  [green]{checks_passed} passed[/green], "
            f"[red]{checks_failed} failed[/red], "
            f"{checks_warned} warnings"
        )

    return checks_failed == 0


def _check_schedule(config, ok, warn) -> None:
    """Describe the daemon's sync cadence and flag settings that cannot work as intended."""
    sched = config.schedule
    window = f", only between {sched.active_hours}" if sched.active_hours else ""
    ok(f"{sched.syncs_per_day} sync(s) a day — about every {sched.interval_hours:.1f} h{window}")
    if sched.syncs_per_day > 12:
        warn("More than 12 syncs a day is rarely useful and costs API quota on every source")
    if sched.active_hours and sched.interval_hours < 0.5:
        warn("The active window is too short for this many syncs; they will bunch up")


def _check_mcp_sources(config, config_path: Path, ok, fail, warn) -> None:
    """Validate the MCP bridge: workspace, tools the agent may call, budgets, agent command."""
    import os
    import shutil

    from workctx.config import looks_like_write_tool
    from workctx.mcp.workspace import McpWorkspace

    ws = McpWorkspace(config, config_path)
    root = ws.root
    probe = root if root.exists() else root.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if os.access(probe, os.W_OK):
        ok(f"Workspace writable: {root}")
    else:
        fail(f"Workspace not writable: {root}")

    for src in config.sources.mcp:
        console.print(f"\n  MCP: {src.name} (server '{src.server.name}')")
        ok(f"{len(src.requests)} request(s), refresh every {src.refresh_hours} h")
        if src.server.allowed_tools:
            ok(f"Allowed tools: {', '.join(src.server.allowed_tools)}")
        else:
            warn(
                "No allowed_tools list: the agent will be told to use read-only tools only, but "
                "an explicit list is safer"
            )
        for tool in src.server.allowed_tools:
            if looks_like_write_tool(tool):
                fail(f"Tool '{tool}' looks like it modifies data; MCP sources are read-only")
        if src.server.budget_per_day is None and src.server.budget_per_month is None:
            warn("No budget_per_day/budget_per_month set; per-request tool-call caps still apply")
        else:
            ok(
                f"Budget: {src.server.budget_per_day or '-'} calls/day, "
                f"{src.server.budget_per_month or '-'} calls/month"
            )
        for req in src.requests:
            per_day = 24 / src.refresh_for(req)
            worst = per_day * req.max_tool_calls
            if src.server.budget_per_day and worst > src.server.budget_per_day:
                warn(
                    f"'{req.id}' could use ~{worst:.0f} calls/day at its cap, over the "
                    f"{src.server.budget_per_day}/day budget; it will be held back when exhausted"
                )
        if src.agent is None:
            ok("No headless agent configured: requests wait for you or your IDE agent")
        else:
            exe = src.agent.command[0]
            found = exe if os.path.isabs(exe) and os.access(exe, os.X_OK) else shutil.which(exe)
            if found and os.path.isabs(exe):
                ok(f"Agent command found: {found}")
            elif found:
                warn(
                    f"Agent '{exe}' is on this shell's PATH ({found}) but the daemon's PATH is "
                    "minimal; use the absolute path in agent.command"
                )
            else:
                fail(f"Agent command not found: {exe}")
        pending = [r for r in ws.pending() if r[0].name == src.name]
        if pending:
            warn(f"{len(pending)} request(s) waiting for an agent: {ws.cli('requests')}")


def _check_jira_connection(jira_config, secret: str, ok, fail, warn) -> None:
    """Test Jira API connectivity (Cloud v3 + DC v2 with PAT)."""
    import httpx

    base = jira_config.base_url.rstrip("/")

    for api_ver, auth_style in [("2", "bearer"), ("3", "basic"), ("2", "basic")]:
        try:
            if auth_style == "bearer":
                resp = httpx.get(
                    f"{base}/rest/api/{api_ver}/myself",
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Accept": "application/json",
                    },
                    timeout=15.0,
                )
            else:
                resp = httpx.get(
                    f"{base}/rest/api/{api_ver}/myself",
                    auth=httpx.BasicAuth(jira_config.auth.username or "", secret),
                    timeout=15.0,
                    headers={"Accept": "application/json"},
                )
            if resp.status_code == 200:
                user = resp.json()
                mode = "DC/PAT" if auth_style == "bearer" else "Cloud"
                ok(f"Jira connected as: {user.get('displayName', 'unknown')} ({mode})")
                return
        except Exception:
            continue

    fail("Jira authentication failed — check token and base URL")


def _check_confluence_connection(conf_config, secret: str, ok, fail, warn) -> None:
    """Test Confluence API connectivity (Cloud + DC with PAT)."""
    import httpx

    base = conf_config.base_url.rstrip("/")

    for api_base, auth_style in [
        (f"{base}/rest/api", "bearer"),
        (f"{base}/wiki/rest/api", "bearer"),
        (f"{base}/wiki/rest/api", "basic"),
    ]:
        try:
            if auth_style == "bearer":
                resp = httpx.get(
                    f"{api_base}/space",
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Accept": "application/json",
                    },
                    params={"limit": 1},
                    timeout=15.0,
                )
            else:
                resp = httpx.get(
                    f"{api_base}/space",
                    auth=httpx.BasicAuth(conf_config.auth.username or "", secret),
                    timeout=15.0,
                    headers={"Accept": "application/json"},
                    params={"limit": 1},
                )
            if resp.status_code == 200:
                mode = "DC/PAT" if auth_style == "bearer" else "Cloud"
                ok(f"Confluence connected ({mode} via {api_base})")
                return
        except Exception:
            continue

    fail("Confluence authentication failed — check token and base URL")


def _check_chromium(ok, warn) -> None:
    """Chromium must exist (its location is pinned outside any cache dir)."""
    from workctx.browsers import chromium_executable

    exe = chromium_executable()
    if exe is None:
        warn("Could not determine the Playwright Chromium location")
    elif not exe.exists():
        warn(
            f"Chromium missing at {exe} — it is re-installed automatically on the next "
            "browser use, or run: playwright install chromium"
        )
    else:
        ok(f"Chromium installed: {exe}")


def _check_sharepoint_browser(sp_config, ok, fail, warn) -> None:
    """Test SharePoint browser-mode connectivity."""
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401

        ok("Playwright available")
        _check_chromium(ok, warn)
    except ImportError:
        fail(
            "Playwright not installed. Run: "
            "uv pip install playwright && playwright install chromium"
        )

    from workctx.auth.sharepoint import get_profile_dir, load_cookies, relogin_hint

    secret_ref = sp_config.auth.secret_ref if sp_config.auth else None
    if not secret_ref:
        fail("auth.secret_ref not configured")
        return

    cookies = load_cookies(secret_ref)
    if cookies:
        ok("SharePoint cookies found in Keychain")

        from workctx.auth.sharepoint import CookieStatus, cookie_status

        site_url = (sp_config.site_url or "").rstrip("/")
        status = cookie_status(site_url, cookies)
        if status is CookieStatus.VALID:
            ok("SharePoint session valid")
        elif status is CookieStatus.REJECTED:
            warn(
                "SharePoint rejected the stored session (the daemon refreshes it silently; "
                f"if that fails run: {relogin_hint(sp_config.name)})"
            )
        else:
            warn(
                "SharePoint could not be reached (throttled or network problem) — "
                "this does not mean the login has expired; try again shortly"
            )
    else:
        warn(f"No SharePoint cookies — run: {relogin_hint(sp_config.name)}")

    profile_dir = get_profile_dir(sp_config.name)
    if any(profile_dir.iterdir()):
        ok(f"Browser profile exists: {profile_dir}")
    else:
        warn(f"No browser profile yet: {profile_dir}")


def _check_transcripts(config, tx_config, ok, fail, warn) -> None:
    """Test Teams-transcripts connectivity: both SharePoint hosts, search and a sample."""
    from workctx.auth.sharepoint import SessionExpiredError
    from workctx.sources.teams_transcripts import TeamsTranscriptSource

    source = TeamsTranscriptSource(
        tx_config,
        sharepoint_sources={sp.name: sp for sp in config.sources.sharepoint},
    )
    issues = source.validate()
    if issues:
        for issue in issues:
            fail(issue)
        return
    ok(f"Login reused from: {tx_config.sharepoint_source or 'standalone cookies'}")
    ok(
        "Scope: "
        + ", ".join(
            part
            for part, enabled in (
                ("own OneDrive", tx_config.include_own),
                ("shared with me", tx_config.include_shared),
                (f"{len(tx_config.sites)} extra site(s)", bool(tx_config.sites)),
            )
            if enabled
        )
    )
    try:
        hits = source._collect_hits()
        ok(f"Found {len(hits)} Teams recording(s) visible to you")
        if not hits:
            warn("No recordings found — are meetings recorded/transcribed in your tenant?")
            return
        for hit in hits[:5]:
            if source._list_transcripts(hit):
                ok("Transcript API works")
                return
        warn("None of the 5 most recent recordings has a transcript (is transcription enabled?)")
    except SessionExpiredError as e:
        fail(f"SharePoint session invalid: {str(e).splitlines()[0]}")
    except Exception as e:
        fail(f"Could not search for Teams recordings: {e}")
    finally:
        source.close()


def _check_outlook(config, src_config, kind: str, ok, fail, warn) -> None:
    """Test Outlook connectivity: browser session -> token -> a one-item API call."""
    from workctx.auth.webtokens import WebSessionExpiredError
    from workctx.sources.outlook import CalendarAdapter, MailAdapter

    sp_by_name = {sp.name: sp for sp in config.sources.sharepoint}
    cls = MailAdapter if kind == "mail" else CalendarAdapter
    source = cls(src_config, sharepoint_sources=sp_by_name)
    issues = source.validate()
    if issues:
        for issue in issues:
            fail(issue)
        return
    ok(f"Browser profile: {src_config.profile_name(sp_by_name)}")
    try:
        client = source._require_client()
        data = client.get_json("/me", {"$select": "EmailAddress,DisplayName"})
        ok(f"Outlook session valid for {data.get('DisplayName') or 'this account'}")
        if kind == "mail":
            folders = source._folder_ids()
            ok(f"Folders: {', '.join(name for _, name in folders)}")
    except WebSessionExpiredError as e:
        fail(f"Outlook session invalid: {e}")
    except Exception as e:
        fail(f"Outlook check failed: {e}")
    finally:
        source.close()


def _check_teams(config, src_config, ok, fail, warn) -> None:
    """Test Teams chat: browser session -> chat-service token -> first page of chats."""
    from workctx.auth.webtokens import WebSessionExpiredError
    from workctx.sources.teams_chat import TeamsChatAdapter

    sp_by_name = {sp.name: sp for sp in config.sources.sharepoint}
    source = TeamsChatAdapter(src_config, sharepoint_sources=sp_by_name)
    ok(f"Browser profile: {src_config.profile_name(sp_by_name)}")
    try:
        session = source._session_provider(False)
        ok(f"Chat service: {session.chat_service}")
        found = source._client(session).probe()
        ok(f"Chat list readable ({found} conversation(s) on the first page)")
        ok(f"Reading the last {src_config.since_days} days of chats")
    except WebSessionExpiredError as e:
        fail(f"Teams session invalid: {e}")
    except Exception as e:
        fail(f"Teams check failed: {type(e).__name__}: {e}")
    finally:
        source.close()


def _check_figma(src_config, ok, fail, warn) -> None:
    """Token present, and each file visible to it (only the cheap metadata call)."""
    from workctx.config import figma_file_key
    from workctx.sources.figma import FigmaClient, FigmaError

    token = get_secret(src_config.token_ref)
    if not token:
        fail(f"No Figma token. Run: workctx auth set {src_config.token_ref}")
        return
    client = FigmaClient(token)
    try:
        for item in src_config.files:
            key = figma_file_key(item)
            try:
                meta = client.meta(key)
                ok(f"{meta.get('name') or key} ({meta.get('editorType') or 'file'})")
            except FigmaError as exc:
                warn(f"{key}: {exc}")
    finally:
        client.close()


def _check_slack(config, src_config, ok, fail, warn) -> None:
    """Test Slack connectivity: browser session -> workspaces -> auth.test per workspace."""
    from workctx.auth.webtokens import WebSessionExpiredError, select_slack_teams
    from workctx.sources.slack import SlackAdapter

    sp_by_name = {sp.name: sp for sp in config.sources.sharepoint}
    source = SlackAdapter(src_config, sharepoint_sources=sp_by_name)
    ok(f"Browser profile: {src_config.profile_name(sp_by_name)}")
    try:
        session = source._session_provider(False)
        teams = select_slack_teams(session.teams, src_config.workspaces)
        if not teams:
            fail("Signed in, but no Slack workspace matched")
            return
        for team in teams:
            client = source._client(team, session)
            who = client.call("auth.test")
            ok(f"Workspace '{team.name}' ({team.domain}): signed in as {who.get('user')}")
    except WebSessionExpiredError as e:
        fail(f"Slack session invalid: {e}")
    except Exception as e:
        fail(f"Slack check failed: {e}")
    finally:
        source.close()
