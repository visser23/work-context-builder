"""YAML configuration loading and Pydantic models."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator


class AuthConfig(BaseModel):
    mode: Literal["api_token", "pat", "basic", "browser"] = "api_token"
    username: str | None = None
    secret_ref: str | None = None


class ConfluenceSource(BaseModel):
    name: str
    base_url: str
    deployment: Literal["auto", "cloud", "datacenter"] = "auto"
    spaces: list[str]
    auth: AuthConfig
    include_attachments: bool = False


class JiraSource(BaseModel):
    name: str
    base_url: str
    deployment: Literal["auto", "cloud", "datacenter"] = "auto"
    projects: list[str]
    auth: AuthConfig
    include_comments: bool = True
    include_changelog: bool = False
    include_attachments: bool = False
    custom_fields_include: list[str] | None = None
    custom_fields_exclude: list[str] | None = None


class SharePointSource(BaseModel):
    name: str
    site_url: str | None = None
    mode: Literal["onedrive_local", "browser"] = "onedrive_local"
    local_path: str | None = None
    doc_library: str = "Shared Documents"
    server_relative_path: str | None = None
    include: list[str] = Field(default_factory=lambda: ["**/*"])
    exclude: list[str] = Field(default_factory=lambda: ["**/~$*", "**/.DS_Store", "**/*.tmp"])
    auth: AuthConfig | None = None


class LocalFolderSource(BaseModel):
    name: str
    paths: list[str]
    include: list[str] = Field(default_factory=lambda: ["**/*"])
    exclude: list[str] = Field(default_factory=lambda: ["**/~$*", "**/.DS_Store", "**/*.tmp"])


class TranscriptsSource(BaseModel):
    """Microsoft Teams meeting transcripts, pulled via SharePoint/OneDrive browser cookies.

    Teams stores meeting recordings (and their transcripts) in the organiser's
    OneDrive or a team site, then shares them with attendees. This source uses
    the same browser session as a ``mode: browser`` SharePoint source to find
    every recording visible to the logged-in user and downloads its transcript.
    """

    name: str
    sharepoint_source: str | None = None
    """Name of a ``mode: browser`` SharePoint source whose login (cookies and
    browser profile) is reused. Recommended."""
    site_url: str | None = None
    """Any URL on your SharePoint tenant. Only needed when ``sharepoint_source``
    is not set (standalone login)."""
    auth: AuthConfig | None = None
    include_own: bool = True
    """Recordings stored in the logged-in user's own OneDrive (meetings they organised)."""
    include_shared: bool = True
    """Recordings other people's OneDrives have shared directly with the user."""
    include_invited: bool = True
    """Every meeting the user was invited to, wherever it was recorded: other
    people's OneDrives (Teams only grants those to invited participants), Teams
    team sites, and any SharePoint site where the user is a contributor
    (including the ``sharepoint_source`` project site). SharePoint Search is
    security-trimmed, so only recordings the user can open are ever seen."""
    include_all_sites: bool = False
    """Also include recordings on any *other* SharePoint site the user merely has
    read access to (e.g. organisation-wide webinars, directorate sites). Can add
    hundreds of meetings the user was not invited to, so it is off by default."""
    sites: list[str] = Field(default_factory=list)
    """Extra SharePoint site URLs whose meeting recordings are always included."""
    since_days: int | None = Field(default=None, ge=1)
    """Only include recordings modified in the last N days (default: all)."""
    exclude_titles: list[str] = Field(default_factory=list)
    """Case-insensitive glob patterns; matching meeting titles are skipped."""

    @model_validator(mode="after")
    def _needs_login_source(self) -> TranscriptsSource:
        if self.sharepoint_source:
            return self
        if not self.site_url:
            raise ValueError(
                f"Transcripts source '{self.name}' needs either 'sharepoint_source' "
                "(reuse an existing browser SharePoint login) or 'site_url'."
            )
        if not self.auth or not self.auth.secret_ref:
            raise ValueError(
                f"Transcripts source '{self.name}': standalone mode needs auth.secret_ref "
                "for cookie storage."
            )
        return self


class BrowserSessionSource(BaseModel):
    """Base for sources that read a web app through a logged-in browser profile.

    Email, calendar and Slack have no app registration or API token here: they
    reuse the persistent Playwright browser profile that already holds your
    single-sign-on session (the same one a ``mode: browser`` SharePoint source
    uses). Credentials are read from that profile at sync time and kept only in
    memory.
    """

    name: str
    sharepoint_source: str | None = None
    """Name of a ``mode: browser`` SharePoint source whose browser profile
    (and therefore SSO session) is reused. Recommended."""
    profile: str | None = None
    """Standalone alternative: a browser-profile name. Create it with
    ``workctx auth relogin <name>``."""

    @model_validator(mode="after")
    def _needs_profile(self) -> BrowserSessionSource:
        if not (self.sharepoint_source or self.profile):
            raise ValueError(
                f"Source '{self.name}' needs either 'sharepoint_source' (reuse an existing "
                "browser SharePoint login) or 'profile' (a standalone browser profile name)."
            )
        return self

    def profile_name(self, sharepoint_sources: dict[str, SharePointSource] | None = None) -> str:
        """Browser-profile directory name this source logs in with."""
        if self.sharepoint_source:
            sp = (sharepoint_sources or {}).get(self.sharepoint_source)
            return sp.name if sp else self.sharepoint_source
        assert self.profile
        return self.profile


class MailSource(BrowserSessionSource):
    """Outlook / Exchange Online mailbox, read through Outlook on the web."""

    mailbox_url: str = "https://outlook.office.com/mail/"
    """Outlook on the web start page (used for login and to obtain an access token)."""
    api_base: str = "https://outlook.office.com/api/v2.0"
    folders: list[str] = Field(default_factory=lambda: ["inbox", "sentitems"])
    """Well-known folder names (inbox, sentitems, archive, drafts, deleteditems,
    junkemail) or display names of your own folders."""
    since_days: int = Field(default=90, ge=1)
    """How far back to read (use 3650 for 'everything'). Older messages already in
    the corpus are kept."""
    max_messages: int = Field(default=50_000, ge=1)
    """Safety cap on messages per folder per run."""
    exclude_senders: list[str] = Field(default_factory=list)
    """Case-insensitive globs on the sender address or name; matches are skipped."""
    exclude_subjects: list[str] = Field(default_factory=list)
    """Case-insensitive globs on the subject; matches are skipped."""
    max_body_chars: int = Field(default=20_000, ge=500)
    trim_quoted_replies: bool = True
    """Cut the quoted earlier messages from replies (they are in their own files)."""


class CalendarSource(BrowserSessionSource):
    """Outlook calendar events (past and upcoming), one file per event."""

    mailbox_url: str = "https://outlook.office.com/mail/"
    api_base: str = "https://outlook.office.com/api/v2.0"
    past_days: int = Field(default=90, ge=0)
    future_days: int = Field(default=60, ge=0)
    include_cancelled: bool = False
    exclude_titles: list[str] = Field(default_factory=list)
    """Case-insensitive globs on the event title; matches are skipped."""
    max_body_chars: int = Field(default=5_000, ge=0)


class SlackSource(BrowserSessionSource):
    """Slack messages from a workspace (or Enterprise Grid org) you are logged in to.

    One Markdown file per conversation per day. Uses your browser session, so it
    sees exactly what you see in Slack; nothing is posted or marked as read.
    """

    client_url: str
    """Your Slack web client URL, e.g. ``https://app.slack.com/client/E0XXXXXXXX/``."""
    since_days: int = Field(default=30, ge=1)
    conversation_types: list[Literal["public_channel", "private_channel", "mpim", "im"]] = Field(
        default_factory=lambda: ["public_channel", "private_channel", "mpim", "im"]
    )
    workspaces: list[str] = Field(default_factory=list)
    """Globs on workspace id, domain or name. Empty = every workspace in the session."""
    include_channels: list[str] = Field(default_factory=list)
    """Globs on channel name (or DM participant names). Empty = all."""
    exclude_channels: list[str] = Field(default_factory=list)
    include_threads: bool = True
    max_channels: int = Field(default=500, ge=1)
    signin_url: str | None = None
    """Your workspace's own sign-in page (e.g. ``https://<org>.enterprise.slack.com/``).
    Used to sign back in silently through SSO when the Slack session has lapsed."""
    sso_button_text: str = "Sign in with"
    """Text of the single-sign-on button on Slack's sign-in page (clicked
    automatically when the session has lapsed)."""


class TeamsChatSource(BrowserSessionSource):
    """Microsoft Teams chat messages: 1:1 chats, group chats, meeting chats and channels.

    One Markdown file per conversation per day, kept up to date as new messages (and
    edits, deletions and reactions) arrive. Uses your browser session - the same one that
    signs you in to Teams on the web - so it sees exactly what you see in Teams; nothing is
    posted, and nothing is marked as read.
    """

    teams_url: str = "https://teams.microsoft.com/v2/"
    """Teams on the web start page (used to sign in and to obtain the chat credentials)."""
    since_days: int = Field(default=30, ge=1)
    """How far back to read (use 365 for a year). Older digests already in the corpus are kept."""
    conversation_types: list[Literal["direct", "group", "meeting", "channel"]] = Field(
        default_factory=lambda: ["direct", "group", "meeting", "channel"]
    )
    """``direct`` 1:1 chats (and your own notes), ``group`` chats, ``meeting`` chats and
    ``channel`` posts in teams you belong to."""
    include_chats: list[str] = Field(default_factory=list)
    """Case-insensitive globs on a conversation title (people's names, meeting subject or
    channel). Empty = all."""
    exclude_chats: list[str] = Field(default_factory=list)
    include_system_events: bool = False
    """Also record "X joined", "topic changed" and similar membership events."""
    max_conversations: int = Field(default=1000, ge=1)
    """Safety cap on conversations read per run (most recently active first)."""


_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,100}$")

# Tool-name prefixes that suggest a tool *changes* something. The mirror is read-only by
# design, so ``workctx doctor`` flags any of these listed under ``allowed_tools``.
WRITE_TOOL_HINTS = (
    "create",
    "update",
    "delete",
    "remove",
    "write",
    "set_",
    "send",
    "add_",
    "generate",
    "upload",
    "save",
    "post",
    "publish",
    "commit",
    "merge",
    "push",
    "edit",
    "patch",
    "import",
    "html_to",
    "use_figma",
)


def looks_like_write_tool(tool: str) -> bool:
    """Heuristic: does this MCP tool name suggest it modifies the remote system?"""
    bare = tool.rsplit("__", 1)[-1].rsplit("/", 1)[-1].lower()
    return bare.startswith(WRITE_TOOL_HINTS)


class McpServer(BaseModel):
    """How the *agent* reaches an MCP server.

    The daemon never connects to this server itself. These details are written into
    each request file so the agent that fulfils it (Cursor, Claude Code, Codex ...)
    knows which of its configured MCP servers to use and which tools it may call.
    """

    name: str
    """The server's name in the agent's own MCP configuration (e.g. ``figma``)."""
    url: str | None = None
    """Remote (streamable HTTP) endpoint, e.g. ``https://mcp.figma.com/mcp``. Informational."""
    command: list[str] | None = None
    """Local (stdio) launch command, as an alternative to ``url``. Informational."""
    docs: str | None = None
    """Link to the server's documentation (shown to the agent)."""
    allowed_tools: list[str] = Field(default_factory=list)
    """Read-only tools the agent may call. Anything else is off limits. Empty means
    "any tool that only reads"."""
    budget_per_day: int | None = Field(default=None, ge=1)
    """Max tool calls per rolling 24 h across this server's requests (a request is not
    raised if its ``max_tool_calls`` would exceed what is left)."""
    budget_per_month: int | None = Field(default=None, ge=1)
    """Max tool calls per rolling 30 days (e.g. Figma View/Collab seats: 20 per month)."""

    @field_validator("allowed_tools")
    @classmethod
    def _valid_tools(cls, tools: list[str]) -> list[str]:
        for tool in tools:
            if not _TOOL_NAME_RE.match(tool):
                raise ValueError(f"Invalid MCP tool name: {tool!r}")
        return tools


class McpRequest(BaseModel):
    """One recurring piece of content the agent is asked to fetch."""

    id: str
    title: str | None = None
    instructions: str
    """What to fetch and how to shape it, written for the agent."""
    targets: list[str] = Field(default_factory=list)
    """URLs / IDs / queries the instructions apply to (e.g. Figma file links)."""
    enabled: bool = True
    refresh_hours: float | None = Field(default=None, gt=0)
    """How often to ask again. Default: the source's ``refresh_hours``."""
    max_tool_calls: int = Field(default=20, ge=1)
    """Budget for one fulfilment. The agent must stop here and report what it did."""
    max_documents: int = Field(default=50, ge=1)
    """At most this many Markdown documents are ingested from the response."""
    freshness_check: str | None = None
    """A cheap check the agent should run first; if nothing changed it reports
    ``unchanged`` and skips the expensive calls."""

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SLUG_RE.match(v) or ".." in v:
            raise ValueError(
                f"Invalid request id {v!r}: use letters, digits, '.', '_' or '-' (no spaces)."
            )
        return v

    @field_validator("instructions")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("instructions must not be empty")
        return v


class McpAgentRunner(BaseModel):
    """Optionally let the daemon launch a headless agent to fulfil requests itself."""

    command: list[str] = Field(min_length=1)
    """Program and arguments (no shell). ``{prompt}``, ``{guide}``, ``{workspace}`` and
    ``{source}`` are substituted. Use an absolute path: the daemon has a minimal PATH."""
    timeout_minutes: int = Field(default=30, ge=1)
    min_interval_minutes: int = Field(default=60, ge=1)
    """Never launch the agent for this source more often than this."""


class McpSource(BaseModel):
    """An MCP server whose content is mirrored by an agent, through request files.

    Not a live API integration: the daemon writes *request files*, an agent with the
    server connected fulfils them by writing Markdown into the response folder, and the
    next sync ingests those files like any other source.
    """

    name: str
    description: str | None = None
    server: McpServer
    requests: list[McpRequest] = Field(min_length=1)
    refresh_hours: float = Field(default=24.0, gt=0)
    """Default cadence for this source's requests (each can override it)."""
    retry_hours: float = Field(default=6.0, gt=0)
    """How long to wait before asking again after the agent reports a failure."""
    agent: McpAgentRunner | None = None

    @field_validator("name")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SLUG_RE.match(v) or ".." in v:
            raise ValueError(
                f"Invalid MCP source name {v!r}: use letters, digits, '.', '_' or '-' (no spaces)."
            )
        return v

    @model_validator(mode="after")
    def _check(self) -> McpSource:
        ids = [r.id for r in self.requests]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"MCP source '{self.name}': duplicate request id(s): {dupes}")
        for req in self.requests:
            for label, cap in (
                ("budget_per_day", self.server.budget_per_day),
                ("budget_per_month", self.server.budget_per_month),
            ):
                if cap is not None and req.max_tool_calls > cap:
                    raise ValueError(
                        f"MCP source '{self.name}': request '{req.id}' allows "
                        f"{req.max_tool_calls} tool calls but server.{label} is only {cap}, "
                        "so it could never run. Lower max_tool_calls or raise the budget."
                    )
        return self

    def refresh_for(self, request: McpRequest) -> float:
        return request.refresh_hours if request.refresh_hours else self.refresh_hours


class McpSettings(BaseModel):
    """Project-wide MCP settings."""

    workspace: str | None = None
    """Where request and response files live. Default: ``<output_root>/_mcp``."""
    max_document_bytes: int = Field(default=2_000_000, ge=1_000)
    """Response documents larger than this are skipped (and reported)."""

    @field_validator("workspace")
    @classmethod
    def _expand(cls, v: str | None) -> str | None:
        return str(Path(v).expanduser()) if v else v


_FIGMA_URL_RE = re.compile(
    r"^https://(?:www\.)?figma\.com/(?:file|design|board|slides)/([0-9A-Za-z]{10,128})"
    r"(?:/branch/([0-9A-Za-z]{10,128}))?(?:[/?#].*)?$"
)


def figma_file_key(value: str) -> str:
    """The file key in a Figma file URL (or ``value`` itself if it already is a key)."""
    value = value.strip()
    match = _FIGMA_URL_RE.match(value)
    if match:
        return match.group(2) or match.group(1)
    if re.fullmatch(r"[0-9A-Za-z]{10,128}", value):
        return value
    raise ValueError(f"Not a Figma file link or key: {value!r}")


class FigmaSource(BaseModel):
    """Text of Figma Design, FigJam and Slides files, read over Figma's REST API.

    Needs a personal access token with ``file_content:read`` and ``file_metadata:read``,
    stored with ``workctx auth set <token_ref>``.
    """

    name: str
    files: list[str] = Field(min_length=1)
    """File links copied from the browser, or bare file keys."""
    token_ref: str = "workctx/figma"
    max_downloads_per_month: int = Field(default=15, ge=1)
    """Cap on whole-file downloads in any 30 days. View and Collab seats get about 20 (fewer
    for files on a Starter plan); Full and Dev seats can set this much higher."""

    @field_validator("files")
    @classmethod
    def _figma_links(cls, v: list[str]) -> list[str]:
        for item in v:
            figma_file_key(item)
        return v


class SourcesConfig(BaseModel):
    confluence: list[ConfluenceSource] = Field(default_factory=list)
    jira: list[JiraSource] = Field(default_factory=list)
    sharepoint: list[SharePointSource] = Field(default_factory=list)
    local_folders: list[LocalFolderSource] = Field(default_factory=list)
    transcripts: list[TranscriptsSource] = Field(default_factory=list)
    mail: list[MailSource] = Field(default_factory=list)
    calendar: list[CalendarSource] = Field(default_factory=list)
    slack: list[SlackSource] = Field(default_factory=list)
    teams_chat: list[TeamsChatSource] = Field(default_factory=list)
    mcp: list[McpSource] = Field(default_factory=list)
    figma: list[FigmaSource] = Field(default_factory=list)

    def all_names(self) -> list[str]:
        """Names of every configured source, across all source types."""
        groups: list[list[Any]] = [
            self.confluence,
            self.jira,
            self.sharepoint,
            self.local_folders,
            self.transcripts,
            self.mail,
            self.calendar,
            self.slack,
            self.teams_chat,
            self.mcp,
            self.figma,
        ]
        return [src.name for group in groups for src in group]

    @model_validator(mode="after")
    def _unique_source_names(self) -> SourcesConfig:
        names = self.all_names()
        seen: set[str] = set()
        for name in names:
            if name in seen:
                raise ValueError(
                    f"Duplicate source name '{name}'. "
                    "Source names must be unique across all source types."
                )
            seen.add(name)

        browser_sp = {sp.name for sp in self.sharepoint if sp.mode == "browser"}
        browser_users: list[Any] = [
            *self.transcripts,
            *self.mail,
            *self.calendar,
            *self.slack,
            *self.teams_chat,
        ]
        for src in browser_users:
            if src.sharepoint_source and src.sharepoint_source not in browser_sp:
                raise ValueError(
                    f"Source '{src.name}' references sharepoint_source "
                    f"'{src.sharepoint_source}', which is not a 'mode: browser' SharePoint source."
                )
        return self


_ACTIVE_HOURS_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


class ScheduleConfig(BaseModel):
    """When the daemon syncs.

    The daemon is opportunistic: it syncs whenever the stalest source is older than
    ``interval_hours`` (and the clock is inside ``active_hours``, if set). ``hour`` and
    ``minute`` are only used by the legacy fixed-time ``install-schedule`` command.
    """

    hour: int = 5
    minute: int = 30
    syncs_per_day: int = Field(default=1, ge=1, le=48)
    """How many syncs per day. With ``active_hours`` they are spread across that window."""
    active_hours: str | None = None
    """Local-time window ``"HH:MM-HH:MM"`` (e.g. ``"07:00-20:00"``) outside which routine
    syncs are not started. May wrap midnight (``"22:00-06:00"``). Manual and Telegram
    syncs ignore it."""

    @field_validator("active_hours")
    @classmethod
    def _valid_window(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        match = _ACTIVE_HOURS_RE.match(v)
        if not match:
            raise ValueError("active_hours must look like '07:00-20:00'")
        h1, m1, h2, m2 = (int(g) for g in match.groups())
        if not (0 <= h1 <= 23 and 0 <= h2 <= 23 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
            raise ValueError("active_hours has an out-of-range time")
        if (h1, m1) == (h2, m2):
            raise ValueError("active_hours start and end must differ")
        return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"

    def _window_minutes(self) -> tuple[int, int] | None:
        if not self.active_hours:
            return None
        match = _ACTIVE_HOURS_RE.match(self.active_hours)
        assert match
        h1, m1, h2, m2 = (int(g) for g in match.groups())
        return h1 * 60 + m1, h2 * 60 + m2

    @property
    def interval_hours(self) -> float:
        """Minimum spacing between routine syncs."""
        window = self._window_minutes()
        if window is None:
            return 24.0 / self.syncs_per_day
        start, end = window
        length = (end - start) % (24 * 60)
        return (length / 60.0) / self.syncs_per_day

    def in_active_hours(self, local_now: datetime) -> bool:
        """True if routine syncs may start at ``local_now`` (a local-time datetime)."""
        window = self._window_minutes()
        if window is None:
            return True
        start, end = window
        minute = local_now.hour * 60 + local_now.minute
        if start < end:
            return start <= minute < end
        return minute >= start or minute < end


class SyncConfig(BaseModel):
    overlap_minutes: int = 15
    reconciliation_days: int = 7
    max_concurrency: int = 4
    large_document_chars: int = 300_000


class TelegramConfig(BaseModel):
    enabled: bool = False
    bot_token_ref: str | None = None
    chat_id_ref: str | None = None


class MacOSNotificationConfig(BaseModel):
    enabled: bool = True


class NotificationsConfig(BaseModel):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    macos: MacOSNotificationConfig = Field(default_factory=MacOSNotificationConfig)


class ProjectInfo(BaseModel):
    id: str
    name: str
    output_root: str
    state_dir: str | None = None

    @field_validator("output_root")
    @classmethod
    def expand_output_root(cls, v: str) -> str:
        return str(Path(v).expanduser())

    @field_validator("state_dir")
    @classmethod
    def expand_state_dir(cls, v: str | None) -> str | None:
        if v:
            return str(Path(v).expanduser())
        return v


class ProjectConfig(BaseModel):
    """Root configuration model for a Work Context Mirror project."""

    version: int = 1
    project: ProjectInfo
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    mcp: McpSettings = Field(default_factory=McpSettings)

    _source_path: Path | None = PrivateAttr(default=None)

    @property
    def source_path(self) -> Path | None:
        """The YAML file this configuration was loaded from (``None`` if built in code)."""
        return self._source_path

    @property
    def mcp_workspace_path(self) -> Path:
        """Folder holding MCP request/response files (outside the corpus proper)."""
        if self.mcp.workspace:
            return Path(self.mcp.workspace)
        return self.output_root_path / "_mcp"

    @property
    def state_dir(self) -> Path:
        if self.project.state_dir:
            return Path(self.project.state_dir)
        import platform

        system = platform.system()
        if system == "Darwin":
            base = Path.home() / "Library" / "Application Support"
        elif system == "Windows":
            base = Path.home() / "AppData" / "Local"
        else:
            base = Path.home() / ".local" / "share"
        return base / "WorkContextMirror" / self.project.id

    @property
    def output_root_path(self) -> Path:
        return Path(self.project.output_root)

    def all_source_names(self) -> list[str]:
        return self.sources.all_names()


def load_config(path: str | Path) -> ProjectConfig:
    """Load and validate a project configuration from a YAML file."""
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with open(config_path) as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise ValueError(f"Invalid configuration file: {config_path}")

    config = ProjectConfig.model_validate(raw)
    config._source_path = config_path.resolve()
    return config
