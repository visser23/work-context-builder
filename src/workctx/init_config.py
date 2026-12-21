"""Interactive configuration generator."""

from __future__ import annotations

import re
from pathlib import Path

import click
import yaml
from rich.console import Console

console = Console()

SYNC_CHOICES = "1 = daily, 2 = twice a day, 4-5 = if you use it all day, up to 48"


def prompt_schedule() -> dict:
    """Ask how often the daemon should sync. Returns a ``schedule:`` mapping."""
    console.print()
    console.print("[bold]Sync frequency[/bold]")
    console.print(
        "  The background daemon syncs opportunistically. Each sync costs API calls on every "
        "source,\n  so pick what you actually need. Browsing a live project all day? 4-5 is "
        "plenty."
    )
    per_day = click.prompt(
        f"Syncs per day ({SYNC_CHOICES})", type=click.IntRange(1, 48), default=1
    )
    schedule: dict = {"syncs_per_day": per_day}
    if per_day > 1 and click.confirm(
        "Restrict routine syncs to working hours (e.g. 07:00-20:00)?", default=False
    ):
        while True:
            window = click.prompt("Active hours (local time, HH:MM-HH:MM)", default="07:00-20:00")
            try:
                from workctx.config import ScheduleConfig

                schedule["active_hours"] = ScheduleConfig(active_hours=window).active_hours
                break
            except ValueError as exc:
                console.print(f"  [red]{exc}[/red]")
    return schedule


def set_schedule_in_file(
    path: Path,
    *,
    syncs_per_day: int | None = None,
    active_hours: str | None = None,
    clear_active_hours: bool = False,
) -> dict:
    """Rewrite only the ``schedule:`` block of a config file, preserving all other text.

    Comments and layout elsewhere in the file are untouched. The result is validated
    (and the original kept) before anything is written. Returns the new mapping.
    """
    from workctx.config import ScheduleConfig, load_config

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    current = dict(data.get("schedule") or {})
    if syncs_per_day is not None:
        current["syncs_per_day"] = syncs_per_day
    if clear_active_hours:
        current.pop("active_hours", None)
    if active_hours is not None:
        current["active_hours"] = active_hours
    # Validate before touching the file (raises ValueError/ValidationError).
    normalised = ScheduleConfig(**current)
    new_map: dict = {}
    for key in ("hour", "minute"):
        if key in current:
            new_map[key] = current[key]
    new_map["syncs_per_day"] = normalised.syncs_per_day
    if normalised.active_hours:
        new_map["active_hours"] = normalised.active_hours
    block = "schedule:\n" + "".join(f"  {k}: {_yaml_scalar(v)}\n" for k, v in new_map.items())

    lines = text.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if re.match(r"^schedule:", ln)), None)
    if start is None:
        sep = "" if text.endswith("\n") or not text else "\n"
        new_text = f"{text}{sep}\n{block}"
    else:
        end = start + 1
        while end < len(lines) and not re.match(r"^[^\s#]", lines[end]):
            end += 1
        # Keep trailing blank/comment lines that belong to whatever follows.
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip()[0] == "#"):
            end -= 1
        new_text = "".join(lines[:start]) + block + "".join(lines[end:])

    # The whole file must still be a valid config before it replaces the original.
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(new_text, encoding="utf-8")
    try:
        load_config(staged)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    staged.replace(path)
    return new_map


def _yaml_scalar(value: object) -> str:
    return f'"{value}"' if isinstance(value, str) else str(value)


def interactive_init() -> None:
    """Generate a starter YAML configuration interactively."""
    console.print("[bold]Work Context Mirror — Project Setup[/bold]")
    console.print()
    console.print(
        "[yellow]Note:[/yellow] This generates a configuration file. "
        "Secrets should be stored separately using 'workctx auth set'."
    )
    console.print()

    project_name = click.prompt("Project name", type=str)
    project_id = click.prompt(
        "Project ID (lowercase, no spaces)",
        type=str,
        default=project_name.lower().replace(" ", "-"),
    )

    import platform

    system = platform.system()
    if system in ("Darwin", "Windows"):
        default_output = str(Path.home() / "Documents" / "WorkContext" / project_id)
    else:
        default_output = str(Path.home() / "work-context" / project_id)
    output_root = click.prompt("Output directory", type=str, default=default_output)

    config: dict = {
        "version": 1,
        "project": {
            "id": project_id,
            "name": project_name,
            "output_root": output_root,
        },
        "schedule": {"syncs_per_day": 1},
        "sync": {
            "overlap_minutes": 15,
            "reconciliation_days": 7,
            "max_concurrency": 12,
            "large_document_chars": 300000,
        },
        "sources": {},
    }

    if click.confirm("Add Confluence source?", default=False):
        conf_name = click.prompt("Confluence source name", default=f"{project_id}-wiki")
        conf_url = click.prompt("Confluence base URL (e.g. https://company.atlassian.net)")
        spaces_raw = click.prompt("Space keys (comma-separated)")
        spaces = [s.strip() for s in spaces_raw.split(",") if s.strip()]
        secret_ref = f"workctx/{project_id}/confluence"
        is_cloud = ".atlassian.net" in conf_url

        auth: dict = {"secret_ref": secret_ref}
        if is_cloud:
            auth["mode"] = "api_token"
            auth["username"] = click.prompt("Atlassian login email")
        else:
            auth["mode"] = "pat"

        config["sources"]["confluence"] = [
            {
                "name": conf_name,
                "base_url": conf_url,
                "deployment": "auto",
                "spaces": spaces,
                "auth": auth,
                "include_attachments": False,
            }
        ]
        console.print(f"  [yellow]Remember:[/yellow] workctx auth set {secret_ref}")

    if click.confirm("Add Jira source?", default=False):
        jira_name = click.prompt("Jira source name", default=f"{project_id}-jira")
        jira_url = click.prompt("Jira base URL (e.g. https://company.atlassian.net)")
        projects_raw = click.prompt("Project keys (comma-separated)")
        projects = [p.strip() for p in projects_raw.split(",") if p.strip()]
        secret_ref = f"workctx/{project_id}/jira"
        is_cloud = ".atlassian.net" in jira_url

        auth = {"secret_ref": secret_ref}
        if is_cloud:
            auth["mode"] = "api_token"
            auth["username"] = click.prompt("Atlassian login email")
        else:
            auth["mode"] = "pat"

        config["sources"]["jira"] = [
            {
                "name": jira_name,
                "base_url": jira_url,
                "deployment": "auto",
                "projects": projects,
                "auth": auth,
                "include_comments": True,
                "include_changelog": False,
                "include_attachments": False,
            }
        ]
        console.print(f"  [yellow]Remember:[/yellow] workctx auth set {secret_ref}")

    if click.confirm("Add SharePoint source?", default=False):
        sp_name = click.prompt("SharePoint source name", default=f"{project_id}-documents")
        local_path = click.prompt("Local OneDrive path to SharePoint library")

        site_url = ""
        if click.confirm("Do you know the SharePoint site URL?", default=False):
            site_url = click.prompt("SharePoint site URL")

        config["sources"]["sharepoint"] = [
            {
                "name": sp_name,
                "site_url": site_url or None,
                "mode": "onedrive_local",
                "local_path": local_path,
                "include": ["**/*"],
                "exclude": ["**/~$*", "**/.DS_Store", "**/*.tmp"],
            }
        ]

    import platform as _plat
    config["notifications"] = {"macos": {"enabled": _plat.system() == "Darwin"}}
    if click.confirm("Enable Telegram notifications?", default=False):
        bot_ref = f"workctx/{project_id}/telegram-bot"
        chat_ref = f"workctx/{project_id}/telegram-chat"
        config["notifications"]["telegram"] = {
            "enabled": True,
            "bot_token_ref": bot_ref,
            "chat_id_ref": chat_ref,
        }
        console.print(f"  [yellow]Remember:[/yellow] workctx auth set {bot_ref}")
        console.print(f"  [yellow]Remember:[/yellow] workctx auth set {chat_ref}")
    else:
        config["notifications"]["telegram"] = {"enabled": False}

    config["schedule"] = prompt_schedule()

    config_filename = f"{project_id}.yaml"
    config_path = Path.cwd() / config_filename

    with open(config_path, "w") as f:
        yaml.dump(config, f, default_flow_style=False, sort_keys=False, allow_unicode=True)

    console.print()
    console.print(f"[green]Configuration written to: {config_path}[/green]")
    console.print()
    console.print("Next steps:")
    console.print("  1. Store secrets: workctx auth set <secret_ref>")
    console.print(f"  2. Validate: workctx doctor --config {config_filename}")
    console.print(f"  3. Initial sync: workctx sync --config {config_filename} --full")
    console.print(f"  4. Background daemon: workctx install-service --config {config_filename}")
