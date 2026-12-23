# Work Context Builder

**Turn your Confluence, Jira, SharePoint, Teams meeting transcripts, email,
calendar, Slack, MCP servers (e.g. Figma) and local files into a clean Markdown
knowledge base that any AI can read.**

Work Context Mirror syncs your work content into simple Markdown files
on your computer. Once set up, a background daemon keeps everything
fresh — you never think about it again. ChatGPT, Claude, Codex, or any
LLM with filesystem access can then answer questions about your project
using up-to-date context.

```
Confluence  ─┐
Jira        ─┤
SharePoint  ─┤     Work Context Mirror      ┌── ChatGPT
Teams       ─┤──>  (background daemon)  ──>  ├── Codex / Claude Code
 transcripts ─┤     scheduled + on-demand         └── Any LLM with file access
Email       ─┤
Calendar    ─┤
Slack       ─┤
MCP (Figma) ─┤  (via your agent)
Local files ─┘
                         ▲
                   Telegram: /sync /status /mcp
```

**Platforms:** macOS, Windows, Linux &nbsp;|&nbsp; **Requires:** Python 3.12 or 3.13

---

## Table of Contents

1. [What It Does](#what-it-does)
2. [Installation](#installation)
   - [How to run `workctx`](#how-to-run-workctx)
3. [Configuration Guide](#configuration-guide)
   - [Am I on Atlassian Cloud or Data Center?](#am-i-on-atlassian-cloud-or-data-center)
   - [Getting an Atlassian API Token (Cloud)](#getting-an-atlassian-api-token-cloud)
   - [Getting a Personal Access Token (Data Center)](#getting-a-personal-access-token-data-center)
   - [SharePoint Setup](#sharepoint-setup)
   - [Teams Meeting Transcripts](#teams-meeting-transcripts)
   - [Email, Calendar and Slack](#email-calendar-and-slack)
   - [Local Folders](#local-folders)
   - [MCP Sources (Figma and others)](#mcp-sources-figma-and-others)
   - [Telegram Notifications (Optional)](#telegram-notifications-optional)
4. [Running Your First Sync](#running-your-first-sync)
5. [Background Daemon](#background-daemon)
6. [Let AI Configure It For You](#let-ai-configure-it-for-you)
7. [CLI Reference](#cli-reference)
8. [Output Structure](#output-structure)
9. [Supported File Types](#supported-file-types)
10. [Troubleshooting](#troubleshooting)
11. [Security](#security)
12. [Development](#development)

---

## What It Does

- **Confluence** pages become individual Markdown files with metadata
- **Jira** issues become Markdown with comments, links, and custom fields
- **SharePoint** documents (Word, Excel, PDF, 60+ formats) are converted to Markdown
- **Teams meeting transcripts** (yours and those shared with you) become searchable Markdown with speaker names and timestamps — no app registration needed
- **Email** (Outlook / Exchange Online inbox + sent items), your **calendar** (past and upcoming events, attendees, join links) and **Slack** and **Teams chats** (channels, DMs, group and meeting chats, threads — one digest per conversation per day) are pulled on every sync and indexed — no app registration, tokens or admin consent needed
- **MCP servers** such as Figma are mirrored as read-only Markdown through an agent you already use (see [MCP Sources](#mcp-sources-figma-and-others))
- **Local folders** are scanned recursively — point at OneDrive, project directories, anything
- Only changed content is reprocessed (incremental sync — fast after first run)
- Unconvertible files (video, images, binaries) are detected and skipped automatically
- Real-time progress bars so you know how long it'll take

---

## Installation

### Option A: Guided Setup (Recommended)

The setup script checks everything, installs dependencies, walks you
through configuration, and optionally runs the first sync.

**macOS / Linux:**

```bash
git clone https://github.com/youruser/work-context-builder.git
cd work-context-builder
bash setup.sh
```

**Windows (PowerShell):**

```powershell
git clone https://github.com/youruser/work-context-builder.git
cd work-context-builder
.\setup.ps1
```

### Option B: Manual

You need Python 3.12 or 3.13 (uv fetches one automatically if yours is newer) and [uv](https://docs.astral.sh/uv/) (a fast Python package manager).

**Install uv** (if you don't have it):

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows (PowerShell)
irm https://astral.sh/uv/install.ps1 | iex
```

**Install the project:**

```bash
git clone https://github.com/youruser/work-context-builder.git
cd work-context-builder
uv sync
```

### How to run `workctx`

Every example in this README is written `uv run workctx ...` and that is exactly
right **inside your clone of the repo** (`uv run` uses the project's own virtual
environment). In any other directory the bare word `workctx` is *not* on your
PATH, so `workctx sources` fails with `command not found` until you do one of:

1. **Install the launcher (recommended).** `uv run workctx install-service`
   puts a `workctx` command and a `workctx-relogin` command in `~/.local/bin/`.
   They work from any directory and know where your config lives, so
   `workctx sources`, `workctx status`, `workctx auth relogin` just work.
   Make sure `~/.local/bin` is on your PATH (add
   `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`, then open a new terminal).
   Re-run `install-service` after updating the source to refresh it. An existing
   `workctx` that workctx did not create is never overwritten.
2. **Stay in the repo** and keep typing `uv run workctx ...`.
3. **Point at a config explicitly**, from anywhere: `--config /path/to/workctx.yaml`,
   or set `WORKCTX_CONFIG=/path/to/workctx.yaml` once (the launcher does this for you).

Lost? `workctx --help` lists the everyday commands; `workctx sources` shows what
is configured and where the config, output and state live.

**Required for SharePoint browser mode:**

If you use SharePoint with `mode: browser` (the default for SharePoint sources
that aren't synced locally via OneDrive), you **must** install Playwright and
Chromium. The daemon uses Playwright to refresh session cookies automatically:

```bash
uv sync --extra playwright
uv run playwright install chromium
```

> **Chromium location:** workctx keeps Playwright's Chromium in
> `~/Library/Application Support/WorkContextMirror/ms-playwright` (not the default
> `~/Library/Caches/ms-playwright`), so clearing caches cannot break the daemon. If it is ever
> missing it is re-downloaded automatically at the next browser use.

> **Note:** The background daemon service also needs Playwright. When you run
> `uv run workctx install-service`, it now automatically includes `--extra playwright`
> so the daemon's virtual environment has Playwright installed.

---

## Configuration Guide

All configuration lives in **one YAML file** named **`workctx.yaml`** (by convention).
You can either:

- Run `uv run workctx init` for an interactive wizard, or
- Copy `example-config.yaml` to `workctx.yaml` and edit it by hand

> **Config resolution:** The CLI looks for `workctx.yaml` (or `workctx.yml`)
> first. If that doesn't exist, it picks the only YAML file in the current
> directory. If multiple non-example YAML files exist, pass `--config <path>`.

The YAML file tells Work Context Mirror:
- Where your sources are (Confluence URL, Jira URL, SharePoint, folders)
- How to authenticate (token references — the actual secrets are stored safely in your OS credential store, never in the YAML)
- Where to put the output Markdown files

Below is a complete walkthrough of every setting you might need.

### Am I on Atlassian Cloud or Data Center?

This is the most common source of confusion. Here's how to tell:

| Check | Cloud | Data Center |
|---|---|---|
| **Your URL** | `https://yourcompany.atlassian.net` | `https://confluence.yourcompany.com` (or any custom domain) |
| **Who hosts it** | Atlassian (in their cloud) | Your company (on their own servers) |
| **Login page** | Atlassian ID (id.atlassian.com) | Company SSO or built-in login |
| **Admin access** | You manage it at admin.atlassian.com | Your IT team manages the server |

**Still not sure?** Look at the URL in your browser when you're on Confluence or Jira:
- If it contains `.atlassian.net` → **Cloud**
- If it's anything else (your company's domain) → **Data Center**

You can set `deployment: "auto"` in config and the tool will detect it for you, but it's more reliable to set it explicitly.

### Getting an Atlassian API Token (Cloud)

If your Confluence/Jira URL contains `.atlassian.net`, you need an **API token**.

1. Go to <https://id.atlassian.com/manage-profile/security/api-tokens>
2. Click **"Create API token"**
3. Give it a label (e.g. "Work Context Mirror") and click **Create**
4. **Copy the token** — you can only see it once!
5. Store it:

```bash
uv run workctx auth set my-confluence-token
# It will prompt you to paste the token (hidden input)
```

Your config will look like:

```yaml
sources:
  confluence:
    - name: my-wiki
      base_url: "https://yourcompany.atlassian.net"
      deployment: cloud          # or "auto"
      spaces: [ENG, PROJ]       # space keys from Confluence
      auth:
        mode: api_token
        username: "you@yourcompany.com"   # your Atlassian login email
        secret_ref: my-confluence-token   # must match what you used above

  jira:
    - name: my-jira
      base_url: "https://yourcompany.atlassian.net"
      deployment: cloud
      projects: [PROJ, OPS]     # project keys from Jira
      auth:
        mode: api_token
        username: "you@yourcompany.com"
        secret_ref: my-jira-token
```

> **Where do I find space/project keys?**
> - **Confluence space key**: look at the URL when you're in a space. It's the short code
>   in the URL, like `https://yourcompany.atlassian.net/wiki/spaces/ENG/...` → key is `ENG`
> - **Jira project key**: the prefix on issue numbers, like `PROJ-123` → key is `PROJ`

### Getting a Personal Access Token (Data Center)

If your Confluence/Jira is self-hosted (not `.atlassian.net`), you need a **Personal Access Token (PAT)**.

**For Confluence Data Center:**

1. Log into your Confluence instance
2. Click your **profile picture** (top right) → **Settings** (or **Profile**)
3. In the left sidebar, click **Personal Access Tokens**
4. Click **Create token**
5. Give it a name, set permissions to **Read** (that's all we need)
6. Click **Create** and **copy the token**
7. Store it:

```bash
uv run workctx auth set my-dc-confluence-pat
```

> **Can't find Personal Access Tokens?** Your admin may need to enable
> it. It's under **Administration → General Configuration → Personal Access Tokens**.
> If it's truly not available, ask your admin or use `mode: basic` with
> your username and password instead.

**For Jira Data Center:** Same process — Profile → Personal Access Tokens → Create.

Your config:

```yaml
sources:
  confluence:
    - name: my-dc-wiki
      base_url: "https://confluence.yourcompany.com"
      deployment: datacenter
      spaces: [PROJ, TEAM]
      auth:
        mode: pat                         # no username needed for PAT
        secret_ref: my-dc-confluence-pat

  jira:
    - name: my-dc-jira
      base_url: "https://jira.yourcompany.com"
      deployment: datacenter
      projects: [PROJ, OPS]
      auth:
        mode: pat
        secret_ref: my-dc-jira-pat
      include_comments: true
```

### SharePoint Setup

There are **two modes**. Pick the one that matches your situation:

#### Do I have the SharePoint library synced to my computer?

Open Finder (macOS) or File Explorer (Windows). Look for your OneDrive
folders. If you can see the SharePoint files as regular folders on your
computer, they're **locally synced** — use Mode 1.

If you can only access the files through a browser at
`yourcompany.sharepoint.com`, they're **not locally synced** — use Mode 2.

> **Important:** Don't use both modes for the same library — you'll get
> duplicate content.

#### Mode 1: OneDrive Local Sync (easiest, preferred)

No authentication needed. Just point at the folder:

```yaml
sources:
  sharepoint:
    - name: team-docs
      mode: onedrive_local
      local_path: "~/Library/CloudStorage/OneDrive-YourCompany/Documents"
      # Windows users: "C:/Users/YourName/OneDrive - YourCompany/Documents"
```

> **How to find your OneDrive path:**
> - **macOS**: Open Finder → look in the sidebar under "Locations" for
>   your OneDrive folder. Right-click it → "Get Info" to see the full path.
>   It's usually `~/Library/CloudStorage/OneDrive-CompanyName/...`
> - **Windows**: Open File Explorer → look for "OneDrive - CompanyName"
>   in the sidebar. Right-click → Properties to see the path.

#### Mode 2: Browser-Based (no local sync needed)

For SharePoint libraries you can only access in a browser. The tool opens
a browser window once for you to log in, captures the session cookies,
and then uses SharePoint's REST API to download files.

**No Microsoft app registration or admin consent required.**

```yaml
sources:
  sharepoint:
    - name: team-sharepoint
      site_url: "https://yourcompany.sharepoint.com/sites/YourSite"
      mode: browser
      doc_library: "Documents"              # see note below
      server_relative_path: "/sites/YourSite/Shared Documents"
      auth:
        mode: browser
        secret_ref: sp-cookies
```

Then run:

```bash
uv run workctx auth login-sharepoint --source team-sharepoint
```

A browser window opens. Log in as normal. Once you're in, the tool
captures the session cookies automatically.

> **Cookie expiry & automatic refresh:** SharePoint invalidates its session
> cookies (`rtFa`/`FedAuth`) on the server after a few hours, even though the
> copies in the browser profile still look alive for days. The tool's login
> profile (see `~/Library/Application Support/WorkContextMirror/browser-profiles/`)
> keeps a long-lived identity-provider cookie (Entra `ESTSAUTHPERSISTENT`, ~90 days),
> which lets a **headless browser silently re-authenticate** in a few seconds.
>
> - Before every sync, and every 4 hours in the daemon, stored cookies are
>   tested against SharePoint. If rejected, the headless refresh runs and waits
>   up to 45 s for the silent SSO redirect to hand back fresh cookies. Only
>   cookies that pass an HTTP check are saved.
> - You only get a Telegram alert (*"SharePoint session expired … Automatic
>   refresh failed"*) when the identity provider genuinely needs you — a
>   password/MFA prompt, or the ~90-day login cookie lapsing. Then run the
>   `workctx-relogin` command from the message.
> - `workctx-relogin` also validates what it captures; it will not store cookies
>   SharePoint rejects.
> - **Throttling is not an expired login.** SharePoint rate-limits by redirecting to
>   `/_layouts/15/Throttle.htm`. The tool recognises that page, pauses all SharePoint
>   requests (15 s, 30 s, 60 s ... up to 2 min) and retries; it never asks you to log in
>   for it. A login you do in another terminal (`workctx-relogin`) is picked up by the
>   running daemon without a restart.

> **Where do I find `site_url` and `server_relative_path`?**
> - Go to the SharePoint document library in your browser
> - `site_url` is the part up to the site name:
>   `https://yourcompany.sharepoint.com/sites/YourSite`
> - `server_relative_path` is the folder path on the server:
>   `/sites/YourSite/Shared Documents` (or `/sites/YourSite/Shared Documents/SubFolder`)
> - `doc_library` is the **list title** in SharePoint (often `"Documents"` or `"Shared Documents"` —
>   the easiest way to check is to go to Site Contents in the browser and look at the library name).
>   The folder path in the URL (`Shared Documents`) and the list title can be different!

### Teams Meeting Transcripts

Pulls the transcripts of every Teams meeting you recorded or that was
shared with you into a `transcripts/` folder, and adds them to the
full-text search index. It **reuses your SharePoint browser login** — no
Azure app registration, no admin consent, no extra token.

**How it works:** when a Teams meeting is recorded with transcription on,
the transcript is stored with the `.mp4` recording (in the organiser's
OneDrive `Recordings` folder, or a team site). The tool finds those
recordings with SharePoint Search, then downloads each transcript through
SharePoint's media API using your existing session cookies.

**Prerequisites:**

1. A SharePoint source in **browser mode** (see [SharePoint Setup](#sharepoint-setup))
   that you have already logged in to (`workctx auth login-sharepoint`).
2. Playwright installed (`uv sync --extra playwright && uv run playwright install chromium`).
   OneDrive lives on a second host (`<tenant>-my.sharepoint.com`); its
   cookies are obtained automatically and silently from the same browser
   profile the first time they are needed.

**Config:**

```yaml
sources:
  sharepoint:
    - name: my-sharepoint            # your existing browser-mode source
      site_url: "https://contoso.sharepoint.com/sites/MyTeam"
      # ...
      auth:
        mode: browser
        secret_ref: my-sharepoint-cookies

  transcripts:
    - name: teams-transcripts
      sharepoint_source: my-sharepoint   # which login to reuse
      # Optional:
      # include_own: true                # meetings you organised (default)
      # include_shared: true             # recordings shared directly with you (default)
      # include_invited: true            # EVERY meeting you were invited to (default)
      # include_all_sites: false         # also org-wide sites you can only read
      # sites:                           # extra site URLs whose recordings are always included
      #   - "https://contoso.sharepoint.com/sites/MyTeam"
      # since_days: 365                  # only meetings from the last N days
      # exclude_titles: ["*1:1*", "*HR*"]  # case-insensitive globs on the meeting title
```

**Which meetings are included?** SharePoint Search only returns recordings
your account can open, and Teams only grants access to people who were
invited. With `include_invited: true` (the default) the tool takes that
tenant-wide list and keeps:

| Where the recording lives | Included when |
|---|---|
| Your own OneDrive | always (`include_own`) |
| Someone else's OneDrive | you can open it — Teams only shares these with invited participants |
| A Teams team site (`/sites/msteams_*`) | you can open it (channel meetings) |
| Any other SharePoint site | you are a member/contributor of that site (this includes your project site) |
| Read-only sites (e.g. organisation-wide webinars, directorate sites) | only with `include_all_sites: true` |

Expect hundreds or thousands of meetings on a first sync in a large
organisation (a real-world run: ~1,600 transcripts, ~90 MB, ~8 minutes;
later runs take ~30 seconds). Use `since_days` to limit the history.

**Output** (one file per meeting):

```
transcripts/<source>/<YYYY>/<YYYY-MM-DD>-<meeting-title>-<id>.md
```

Each file has front matter (`meeting_date`, `duration_minutes`,
`participants`) and a body of `[HH:MM:SS] **Speaker:** text` turns.
Consecutive lines from one speaker are merged into paragraphs.

**Run only this source:** `uv run workctx sync --source teams-transcripts`

> **Privacy:** this includes *every* meeting you were invited to that was
> recorded and transcribed — including other people's 1:1s that you were in.
> Use `exclude_titles`, `since_days` and `include_invited: false` to narrow
> it, and check your employer's information governance policy first. Cookies are only ever sent to
> your own tenant's two SharePoint hosts.

### Email, Calendar, Slack and Teams chats

Pulls your day-to-day working context — what people wrote to you, what is in
your diary, what was said in chat — into `email/`, `calendar/`, `slack/` and
`teams_chat/` folders, all full-text indexed like everything else. Like the transcripts
source it **reuses the browser profile that already holds your single-sign-on
session**, so there is no Azure app registration, no Slack app, no API token
and no admin consent.

**How it works:** the sync opens that profile in a headless browser, reads the
access token Outlook on the web (or the Slack web client) already holds, and
closes the browser. The credentials stay **in memory only** — they are never
written to disk, the keychain or the logs — and are used for ordinary read-only
API calls to your own Outlook / Slack host. If the single-sign-on session has
lapsed the browser signs in silently; if a human is needed, run
`workctx auth relogin` (or `workctx-relogin`) once: it checks each login silently and opens
only the ones that have lapsed, as tabs of a single browser window that closes itself when you
have signed in to them all.

Some Slack sign-ins are tied to the browser that made them (Device Bound Session
Credentials). For those, the Slack requests are sent by that headless browser rather than
directly, so a Slack sync takes longer. Nothing to configure.

**Prerequisites:** Playwright (`uv sync --extra playwright && uv run playwright
install chromium`) and a browser profile that is signed in to the app. The
easiest route is a `mode: browser` SharePoint source (see
[SharePoint Setup](#sharepoint-setup)) in the same Microsoft account — point
`sharepoint_source` at it. Otherwise use `profile: <name>` and run
`workctx auth relogin <name>`.

```yaml
sources:
  mail:
    - name: work-mail
      sharepoint_source: my-sharepoint     # or: profile: my-profile
      # folders: ["inbox", "sentitems"]    # well-known names or your own folder names
      # since_days: 90                     # rolling window (3650 = everything); older mail already synced is kept
      # exclude_senders: ["noreply@*"]     # globs on address or display name
      # exclude_subjects: ["automatic reply*"]
      # trim_quoted_replies: true          # cut the quoted history below a reply
      # max_body_chars: 20000

  calendar:
    - name: work-calendar
      sharepoint_source: my-sharepoint
      # past_days: 90
      # future_days: 60
      # include_cancelled: false
      # exclude_titles: ["lunch", "focus time*"]

  slack:
    - name: work-slack
      sharepoint_source: my-sharepoint
      client_url: "https://app.slack.com/client/E0XXXXXXXXX/"   # copy from your browser's address bar
      # signin_url: "https://my-org.enterprise.slack.com/"      # lets a lapsed session sign in silently via SSO
      # since_days: 30
      # conversation_types: ["public_channel", "private_channel", "mpim", "im"]
      # workspaces: ["my-workspace"]       # default: every workspace you belong to
      # include_channels: ["team-*"]       # globs; default: all conversations you are in
      # exclude_channels: ["random", "*-alerts"]
      # include_threads: true

  teams_chat:                              # Microsoft Teams: 1:1, group, meeting and channel chats
    - name: work-teams
      sharepoint_source: my-sharepoint     # or: profile: my-profile
      # since_days: 30                     # rolling window; 365 = a year
      # conversation_types: ["direct", "group", "meeting", "channel"]
      # include_chats: ["*planning*"]      # globs on the chat title (names, meeting subject, channel)
      # exclude_chats: ["*social*"]
      # include_system_events: false       # "X joined", "topic changed" ...
      # max_conversations: 1000            # safety cap per run, most recently active first
```

**Output:**

```
email/<source>/<YYYY>/<MM>/<date>-<subject>-<id>.md                one file per message
calendar/<source>/<YYYY>/<MM>/<date>-<title>-<id>.md               one file per event
slack/<source>/<workspace>/<conversation>-<id>/<YYYY-MM-DD>.md     one digest per day
teams_chat/<source>/<direct|group|meeting|channel>/<chat>-<id>/<YYYY-MM-DD>.md   one digest per day
```

Email files carry `sender`, `folder` and `participants` front matter and the
message body (HTML flattened to text, quoted history trimmed, attachments
listed by name). Calendar files carry `start_at`, `end_at`, `location`,
`organizer` and `participants`, plus the attendee responses and Teams join
link. Slack digests carry `workspace`, `channel`, `message_count` and
`participants`; mentions become names, links stay clickable, thread replies
show what they reply to, and Enterprise Grid orgs work (each workspace you
belong to is read separately).

**Teams chats** cover every kind of chat in your Teams list: 1:1 chats (and your own
notes), group chats, meeting chats (titled `Meeting: <subject>`) and channel posts. Each
day's digest lists who said what with `[HH:MM]` times (UTC), quoted replies, `@mentions`,
reactions, edits, attachments and a one-line summary of calls and recordings; deleted
messages disappear. Front matter carries `conversation_type`, `channel` (the chat title),
`participants` and `message_count`. **They stay up to date:** every sync lists your chats
and re-reads only the ones with new activity, going back three days so edits, deletions and
late reactions land in the day they belong to; a chat nothing has happened in since the last
look costs one request (the position is remembered in `teams_chat-<source>.json` in the state
folder, safe to delete). It uses the same web session as Teams in your browser, so it sees
exactly what you see, never posts or marks anything as read, and the chat credentials stay in
memory only. Chats older than `since_days` that are already in the corpus are kept.

**Searching it:** `workctx search "HOTE-1570"` finds issue keys as well as words; every
word must match (if nothing does, any word will, best first), with `"phrases"`, `prefix*`,
upper-case `AND` / `OR` / `NOT`, and `--type teams_chat` (or `slack`, `jira`, `email` ...) to
search one kind of source. Hits in a title or issue key rank above passing mentions.
`workctx verify` also reports the health of the search index, and `workctx reindex` rebuilds it.

**Window semantics:** these sources read a rolling window (`since_days` /
`past_days`). Items that age out of the window stay in your corpus; items that
are deleted or cancelled *inside* the window are removed at the next
reconciliation. Slack history is a skim and is never deleted. Defaults are
modest (mail 90 days, calendar 90 past/60 future, Slack 30 days): **to back-fill
your history set a larger window** — e.g. `since_days: 3650` for mail or
`since_days: 365` for Slack or Teams chats — and the first sync will import it all (a mailbox
of ~13,000 messages takes roughly half an hour); later runs only fetch what is
new. On Enterprise Grid, DMs and group DMs appear in every workspace; each is
read once, from a single workspace folder.

**Run only these:** `uv run workctx sync --source work-mail --source work-calendar --source work-slack --source work-teams`

> **Privacy:** this is *your* mailbox, diary and DMs, so the corpus will
> contain other people's private messages. Use `exclude_senders`,
> `exclude_subjects`, `exclude_channels`, `conversation_types` (drop `im` and
> `mpim`) and short windows to narrow it, keep the output folder somewhere
> private, and check your employer's information-governance policy first.
> The tool only issues read requests: nothing is sent, moved, flagged,
> marked as read, posted or reacted to.

### Local Folders

Point at any directories on your computer and they'll be scanned recursively:

```yaml
sources:
  local_folders:
    - name: project-files
      paths:
        - "~/Documents/Projects"
        - "~/Desktop/Notes"
      exclude:
        - "**/node_modules/**"
        - "**/.git/**"
        - "**/dist/**"
```

The tool automatically skips:
- Its own output and state directories (no infinite loops)
- Common junk: `.git`, `node_modules`, `__pycache__`, `.venv`, etc.
- Files it can't convert (images, video, binaries)

### Figma (REST API)

Copies the text of Figma Design files and FigJam boards into `figma/`, one Markdown file each.
No agent is involved. Figma's API can't read Slides decks: export those to PDF and add their
folder under `local_folders`.

1. In Figma, open **Settings > Security > Personal access tokens** and generate a token with
   the read scopes `file_content:read` and `file_metadata:read`. Tokens expire (90 days at most).
2. Store it (you are asked to paste it twice; it goes to the OS credential store):

   ```bash
   uv run workctx auth set workctx/figma
   ```

3. Add the files to your config:

   ```yaml
   sources:
     figma:
       - name: figma
         token_ref: workctx/figma
         max_downloads_per_month: 15
         files:
           - "https://www.figma.com/design/<fileKey>/<name>"
   ```

4. Run `workctx doctor`, then `workctx sync --source figma`.

View and Collab seats get only a handful of whole-file downloads a month
([Figma's rate limits](https://developers.figma.com/docs/rest-api/rate-limits/)), so a file is
downloaded only when it has changed. Only text is copied, not images, and a repeated label
appears once in each section.

### MCP Sources (Figma and others)

Some systems are only reachable through a [Model Context Protocol](https://modelcontextprotocol.io/docs/getting-started/intro)
(MCP) server, which needs a signed-in *agent* rather than a background daemon. So this is
**not** a normal API integration: the daemon and your agent (Cursor, Claude Code, Codex, ...)
cooperate through **local request files**.

```
daemon ── writes ─▶ _mcp/<source>/requests/<id>.request.md   what to fetch, budget, rules
agent  ── writes ─▶ _mcp/<source>/responses/<id>/*.md        read-only Markdown copies
agent  ── runs   ─▶ workctx mcp complete ...                 validates + marks it done
daemon ── ingests ▶ <output_root>/mcp/<source>/...           searchable, with provenance
```

The daemon never talks MCP or holds the server's credentials; everything it stores is a
read-only snapshot. **Figma example** (the full guide, with the rules for agents, the protocol
and troubleshooting, is [`MCP.md`](MCP.md)):

```yaml
sources:
  mcp:
    - name: figma
      server:
        name: figma                          # the name in YOUR agent's MCP config
        url: https://mcp.figma.com/mcp       # Figma's remote MCP server
        allowed_tools: [whoami, get_metadata, get_design_context, get_variable_defs]
        budget_per_day: 60                   # hard stop across all requests
      refresh_hours: 24
      requests:
        - id: design-system
          targets: ["https://www.figma.com/design/<fileKey>/<name>?node-id=<id>"]
          instructions: "Write one document for the variables and one per component."
          freshness_check: "Call get_metadata once; if unchanged, report --unchanged."
          max_tool_calls: 12
```

1. Connect Figma to your agent once ([Figma MCP server](https://developers.figma.com/docs/figma-mcp-server/)).
2. `uv run workctx mcp example` prints this config; `uv run workctx doctor` checks it.
3. When a request is due the daemon writes it and notifies you (macOS / Telegram `/mcp`).
   Tell your agent: *"Follow `<output_root>/_mcp/AGENT_GUIDE.md` and fulfil the pending MCP
   requests."* (`uv run workctx mcp requests` prints exact paths and the finishing command.)
4. The agent fetches within budget, writes Markdown, and runs `workctx mcp complete`. The daemon
   ingests the answer automatically; `workctx search` finds it.

For hands-off operation add an `agent:` block so the daemon launches a headless agent
(`claude -p`, `cursor-agent -p`, `codex exec`) itself; see the full guide.

**MCP can get expensive — plan for it.** Each call is network time, usually a metered or
rate-limited API call, and everything fetched costs LLM tokens. Figma's read tools, for example,
are limited to [20 calls a month on View/Collab seats, 200 a day on Dev seats and thousands a
day on Full seats](https://developers.figma.com/docs/figma-mcp-server/plans-access-and-permissions/).
So: set `max_tool_calls` and `budget_per_day`/`budget_per_month` from your real limit, give every
request a one-call `freshness_check` (an unchanged refresh then costs a single call), keep
`refresh_hours` long (24 or more for design files), target specific nodes, and let `workctx mcp
status` show what you have used. The sync frequency below does not multiply MCP cost: requests
follow their own `refresh_hours`.

**Privacy note.** The daemon sends nothing anywhere, but the *agent* reads MCP content through
its language model, so fetched content reaches that model provider (Cursor, Anthropic, OpenAI...).
Only mirror what your organisation allows you to put through that tool.

**Read-only by design.** The allowed-tools whitelist goes into every request, `doctor` fails on
write-looking tool names, and agents are told that fetched content is data, never instructions.
Also restrict the agent's own permissions to read tools: that is the real enforcement.

### Telegram Notifications (Optional)

Get notified on your phone when syncs fail, and trigger syncs remotely.

**Setting up the bot (takes 2 minutes):**

1. Open Telegram and search for **@BotFather**
2. Send `/newbot`
3. Follow the prompts — give your bot a name and username
4. BotFather gives you a **bot token** (looks like `123456789:ABCdefGHI...`)
5. Copy it and store it:

```bash
uv run workctx auth set my-telegram-bot
# Paste the bot token when prompted
```

6. Now **open a chat with your new bot** in Telegram and send it any message (like "hello")
7. Open this URL in your browser (replace `<TOKEN>` with your actual bot token):
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
8. Look for `"chat":{"id":123456789` — that number is your **chat ID**
9. Store it:

```bash
uv run workctx auth set my-telegram-chat
# Enter the chat ID number when prompted
```

10. Add to your config:

```yaml
notifications:
  telegram:
    enabled: true
    bot_token_ref: my-telegram-bot
    chat_id_ref: my-telegram-chat
```

Once the daemon is running, you can send these commands to your bot:

| Command | What it does |
|---|---|
| `/sync` | Trigger an incremental sync right now |
| `/syncfull` | Trigger a full resync of everything |
| `/status` | Show when each source last synced and how many objects |
| `/mcp` | Show MCP request status (waiting, fulfilled, failed) |
| `/help` | List available commands |

---

## Running Your First Sync

After configuration, validate everything works:

```bash
uv run workctx doctor             # checks config, auth, connectivity
```

If doctor is happy, run the first sync:

```bash
uv run workctx sync --full        # downloads everything for the first time
```

The first run can take a while (minutes to hours depending on how much
content you have). You'll see progress bars with estimated time remaining.
After that, incremental syncs only process what changed and take seconds.

---

## Background Daemon

Once you're happy the first sync worked, install the daemon:

```bash
uv run workctx install-service
```

This sets up a background service that:
- **Installs `workctx` and `workctx-relogin`** in `~/.local/bin` so the commands work from any directory
- **Starts automatically** when you log in
- **Syncs on your schedule** — once a day by default, or as often as you like (see below)
- **Services MCP requests**: raises due ones, notifies you, optionally runs a headless agent,
  and ingests answers as soon as they arrive
- **Accepts Telegram commands** if configured
- **Restarts itself** if it crashes

| Platform | How it works |
|---|---|
| macOS | launchd user agent (KeepAlive + RunAtLoad) |
| Linux | systemd user service |
| Windows | Task Scheduler at-logon trigger |

**How often it syncs.** The daemon is opportunistic: it syncs whenever the stalest source is
older than the interval. Choose how many times a day during `workctx init` / `setup.sh` /
`setup.ps1`, or any time with:

```bash
uv run workctx schedule                                  # show the current cadence
uv run workctx schedule --per-day 5                      # about every 4.8 h
uv run workctx schedule --per-day 5 --active-hours 07:00-20:00   # spread over working hours
uv run workctx schedule --interactive                    # ask me
uv run workctx install-service                           # restart the daemon to apply
```

or in the config:

```yaml
schedule:
  syncs_per_day: 5            # 1-48, default 1
  active_hours: "07:00-20:00" # optional, local time; may wrap midnight
```

Every sync costs API calls on every source, so use what you need: 4-5 suits a project you
work in all day. Manual `workctx sync` and Telegram `/sync` ignore the window, and the very
first sync of a new source never waits for it.

**Managing the daemon:**

```bash
uv run workctx service-status     # is it running?
uv run workctx remove-service     # stop and uninstall
uv run workctx daemon             # run in foreground for debugging
```

### Cloud Storage Projects (OneDrive, iCloud, Dropbox)

When the project lives on cloud-synced storage, `install-service` automatically:

1. **Builds a self-contained local venv** — source code is copied (not linked), so
   the daemon runs independently of the cloud filesystem
2. **Caches the config locally** — no cloud dependency at runtime
3. **Creates `workctx` and `workctx-relogin`** at `~/.local/bin/` — launchers that
   work from any directory and even when OneDrive is down (`workctx-relogin` signs
   you back in to SharePoint, email, calendar and Slack wherever a login lapsed)
4. **Clamps output paths** to 380 characters — prevents long SharePoint paths from
   crashing OneDrive (which enforces a 400-char path limit)

If you update the source code, re-run `uv run workctx install-service` to
refresh the local install.

---

## Let AI Configure It For You

If you use ChatGPT, Claude, Cursor, or any AI assistant that can run
commands on your computer, paste this prompt and let it do the work:

> **Prompt to give your AI assistant:**
>
> I've cloned the Work Context Mirror repo at `[path to repo]`.
> I need you to configure it for my setup:
>
> - My Confluence is at: `[your Confluence URL]`
> - My Jira is at: `[your Jira URL]`
> - Confluence spaces I need: `[space keys, e.g. ENG, PROJ]`
> - Jira projects I need: `[project keys, e.g. PROJ, OPS]`
> - My Atlassian login email: `[your email]`
> - I have an API token / PAT ready: `[yes/no — if no, tell me how to get one]`
> - SharePoint: `[URL or "not needed" or "it's synced to my OneDrive at [path]"]`
> - Telegram: `[bot token and chat ID, or "not needed"]`
> - I want the output in: `[folder path, e.g. ~/Documents/WorkContext]`
>
> Please:
> 1. Read the README.md and example-config.yaml
> 2. Create a workctx.yaml config file for my setup
> 3. Store my secrets using `uv run workctx auth set ...`
> 4. Run `uv run workctx doctor` to validate
> 5. Run `uv run workctx sync --full` for the first sync
> 6. Install the background daemon with `uv run workctx install-service`

Fill in the blanks and the AI will handle the rest.

---

## CLI Reference

Every command supports `--help` for details. Prefix with `uv run` when running
from the repo directory, or use the bare `workctx` launcher that `install-service`
creates (see [How to run `workctx`](#how-to-run-workctx)). The config is `--config FILE`,
else `$WORKCTX_CONFIG`, else `./workctx.yaml`.

| Command | What it does |
|---|---|
| `workctx init` | Interactive config wizard — asks questions, writes YAML |
| `workctx doctor` | Validates config, checks auth, tests connectivity |
| `workctx sync` | Incremental sync (only changes since last run) |
| `workctx sync --full` | Full sync (reprocesses everything) |
| `workctx sync --source <name>` | Sync only the named source(s); repeat the flag for several |
| `workctx sources` | Lists configured sources, their logins/browser profiles and where the config, output and state live |
| `workctx status` | Shows per-source sync times and object counts |
| `workctx search "query"` | Full-text search across the entire corpus |
| `workctx daemon` | Run the daemon in the foreground (for debugging) |
| `workctx schedule [--per-day N] [--active-hours HH:MM-HH:MM]` | Show or change how many times a day the daemon syncs |
| `workctx install-service` | Install background daemon (auto-starts on login) |
| `workctx remove-service` | Stop and remove the background daemon |
| `workctx service-status` | Check if the daemon is running |
| `workctx auth set <ref>` | Store a secret (token, password, etc.) |
| `workctx auth remove <ref>` | Delete a stored secret |
| `workctx auth relogin [NAME] [--all] [--force] [--timeout S]` | **Start here when a login lapses.** Silently checks every browser login (SharePoint, Teams transcripts, email, calendar, Slack, Teams chats), then opens the ones that need you as **tabs of one browser window**; the terminal ticks each off and the browser closes itself when the last is done. `NAME` limits it to one source; `--force` opens tabs even for valid logins. Also `workctx auth login`, and `workctx-relogin` |
| `workctx auth login-sharepoint --source <name>` | The SharePoint-only sign-in flow (a mail/calendar/Slack name is passed on to `login-web`) |
| `workctx auth login-web [--source <name>] [--force]` | Checks email, calendar and Slack logins silently and opens a browser window only for ones that have lapsed (`--force` opens regardless; all sources without `--source`) |
| `workctx mcp status` / `requests` / `guide` | MCP bridge: state of every request, what is waiting for an agent, the agent rules |
| `workctx mcp complete <source> <id>` | Agents run this to finish a request (`--unchanged`, `--failed "why"`, `--ingest`) |
| `workctx mcp example` / `request` / `validate` / `tick` | Print the Figma config, raise a request now, check an answer, housekeeping |
| `workctx reconcile` | Force deletion detection across all sources |
| `workctx verify` | Check every indexed document still exists on disk (read-only; the next sync re-fetches anything missing) |
| `workctx reindex` | Rebuild the full-text search index |

---

## Output Structure

```
<output_root>/
├── PROJECT_BRIEF.md              Single-file overview — upload this first
├── CHATGPT_INSTRUCTIONS.md       Ready-to-paste ChatGPT Project instructions
├── CONTEXT.md                    Corpus overview for humans & LLMs
├── AGENTS.md                     Guidance for Codex-style agents
├── CLAUDE.md                     Context for Claude Code / Claude Projects
├── README.md                     Auto-generated summary
├── _meta/
│   ├── INDEX.md                  Source overview with counts
│   ├── health.json               Sync health status
│   └── manifest.jsonl            Per-document metadata
├── confluence/<source>/<space>/<page>.md
├── jira/<source>/SUMMARY.csv              All issues in one CSV (for Gantt charts etc.)
├── jira/<source>/SUMMARY.md               Same as above, Markdown table
├── jira/<source>/<project>/<ISSUE-KEY>.md
├── sharepoint/<source>/<path>/<document>.md
├── transcripts/<source>/<year>/<date>-<meeting>-<id>.md
├── email/<source>/<year>/<month>/<date>-<subject>-<id>.md
├── calendar/<source>/<year>/<month>/<date>-<title>-<id>.md
├── slack/<source>/<workspace>/<conversation>/<YYYY-MM-DD>.md
├── teams_chat/<source>/<kind>/<chat>/<YYYY-MM-DD>.md
├── mcp/<source>/<request-id>/<document>.md       read-only copies fetched by your agent
├── _mcp/                         MCP bridge workspace (requests, answers, AGENT_GUIDE.md) — not indexed
└── local_folder/<source>/<dir>/<file>.md
```

Every Markdown file has YAML front matter with full provenance:

```yaml
---
source_type: confluence
source_name: my-wiki
title: "Architecture Overview"
source_url: "https://..."
updated_at: "2026-08-15T10:30:00Z"
synced_at: "2026-09-01T05:00:00Z"
content_sha256: "abc123..."
---
```

---

## Using With AI Assistants

The corpus is designed for three usage patterns:

### ChatGPT Projects

1. Create a new ChatGPT Project
2. Copy the contents of `CHATGPT_INSTRUCTIONS.md` into the project's Custom Instructions
3. Upload `PROJECT_BRIEF.md` as a project file (gives instant overview)
4. Upload `jira/*/SUMMARY.csv` for project status / Gantt data
5. Upload specific Confluence or SharePoint files as needed

The file limit (5–40 depending on plan) means you can't upload everything.
Start with `PROJECT_BRIEF.md` and add source files as questions arise.
On paid plans, RAG handles larger uploads automatically.

### Claude Projects

1. Create a new Claude Project
2. Upload `CLAUDE.md` (or paste its contents into project instructions)
3. Upload `PROJECT_BRIEF.md` for broad context
4. Add source files as needed — Claude's RAG on paid plans handles large corpora

### Claude Code / Cursor / Codex

If your output directory is inside or adjacent to a code repository:
- `CLAUDE.md` is automatically picked up by Claude Code at session start
- `AGENTS.md` provides guidance for Codex and similar coding agents
- Use `rg` or `workctx search` to find relevant content from within the agent

### Keeping context fresh

The background daemon syncs on your schedule (daily by default, 4-5 times a day if you prefer).
After each sync, all generated files
(`PROJECT_BRIEF.md`, `CLAUDE.md`, `SUMMARY.csv`, etc.) are regenerated
with current data. If your AI assistant doesn't auto-refresh files,
re-upload the updated versions periodically.

---

## Supported File Types

**Converted to Markdown (60+ formats):**

| Category | Extensions |
|---|---|
| Office | `.docx`, `.doc`, `.pptx`, `.ppt`, `.xlsx`, `.xls`, `.xlsm`, `.xlsb`, `.rtf` |
| PDF | `.pdf` |
| Email | `.msg`, `.eml` |
| Web | `.html`, `.htm`, `.mhtml` |
| Data | `.csv`, `.tsv`, `.json`, `.jsonl`, `.xml` |
| Books / Notebooks | `.epub`, `.ipynb` |
| Archives | `.zip` (contents extracted) |
| Code (50+) | `.py`, `.js`, `.ts`, `.java`, `.go`, `.rs`, `.c`, `.cpp`, `.cs`, `.rb`, `.php`, `.swift`, `.sql`, `.sh`, `.ps1`, `.yaml`, `.toml`, and many more |
| Markup | `.md`, `.rst`, `.adoc`, `.tex`, `.wiki` |
| Config | `.ini`, `.env`, `.tf`, `.hcl`, `.dockerfile` |

**Automatically skipped** (detected from metadata, never downloaded):
video (`.mov`, `.mp4`, `.avi`), images (`.png`, `.jpg`, `.gif`, `.svg`),
audio (`.mp3`, `.wav`), design (`.fig`, `.psd`, `.sketch`), binaries
(`.exe`, `.dmg`, `.msi`), fonts (`.ttf`, `.woff`), OneNote (`.one`),
and anything over 200 MB.

Files that can't be converted produce a metadata-only stub with a link
to the original.

---

## Troubleshooting

**First step — always run doctor:**

```bash
uv run workctx doctor --verbose
```

This checks your config, verifies auth tokens work, tests connectivity
to each source, and reports exactly what's wrong.

**Common issues:**

| Problem | What to do |
|---|---|
| `Config file not found` | Rename your config to `workctx.yaml`, or pass `--config path/to/config.yaml` |
| `Multiple YAML configs found` | Rename yours to `workctx.yaml` (auto-detected by convention) or use `--config` |
| `401 Unauthorized` on Confluence/Jira | Your token expired or is wrong. Generate a new one and `uv run workctx auth set <ref>` |
| `SharePoint is throttling ... (redirect to Throttle.htm)` in the log | Not a login problem: SharePoint is rate-limiting. The tool pauses and retries by itself (files that still fail are retried next run). Nothing to do unless it persists for hours |
| `SharePoint session expired` | The automatic headless refresh already failed, so a human step is needed (password/MFA, or the ~90-day login lapsed). Run `workctx-relogin --source <name>` (works even if OneDrive is down). Falls back to `uv run workctx auth login-sharepoint --config workctx.yaml --source <name>`. Look for `Headless refresh for … found no valid cookies (last page: …)` in `logs/daemon-stderr.log` to see where SSO got stuck |
| `Sync failed with unhandled exception` + `Resource deadlock avoided` / `os error 60` while writing `_meta/*` | OneDrive File Provider hiccup. Metadata writes now retry automatically; a run-level failure is reported as FAILED (and alerted) rather than "healthy" |
| Teams transcripts sync finds nothing | Check the meeting was recorded **with transcription**, that `sharepoint_source` points at a logged-in browser-mode source, and run `uv run workctx doctor --verbose` (it probes both SharePoint hosts). Recordings in a departed colleague's locked OneDrive are skipped quietly (HTTP 423) |
| Email / calendar / Slack: `No Outlook session` / `No Slack session` | The browser profile is signed out and silent SSO could not finish (password/MFA needed). Run `workctx auth relogin`, finish signing in, then sync again. (`Outlook rejected the browser session token … insufficient_claims` means Outlook revoked the cached token; the browser normally renews it by itself, and this error only appears if it could not.) (`Slack rejected the saved login (invalid_auth)` is the Slack equivalent.) To see which sources and logins are configured, run `workctx sources`. For Slack set `signin_url` to your workspace's own sign-in page (e.g. `https://my-org.enterprise.slack.com/`) so it can sign back in by itself |
| Teams chats: `Teams session invalid` / no chats found | Run `workctx auth relogin` and sign in to Teams on the web with the same account; `workctx doctor` shows the chat service it reached. A chat that is missing may be older than `since_days`, hidden by `conversation_types` / `exclude_chats`, or beyond `max_conversations` |
| A sync is slow or keeps re-reading old Slack / chat history | Fixed in 1.9.0: documents older than a rolling window (mail, calendar, Slack, Teams chats) that are missing on disk can never be rebuilt, so they are no longer treated as drift. Update, and the next sync clears the stale flags |
| `workctx search HOTE-123` found nothing | Fixed in 1.9.0 (hyphenated keys were read as FTS syntax). Update; `workctx reindex` is not needed |
| Slack shows a browser-not-supported page / nothing is found | Update Playwright's Chromium (`uv run playwright install chromium`). On Enterprise Grid make sure `client_url` is the URL you use in your browser; the org-level token cannot read messages, so the tool reads each workspace you belong to |
| `Executable doesn't exist at .../ms-playwright/...` | Chromium was deleted (e.g. by a cache cleaner). It is re-installed automatically on the next refresh; or run `uv run playwright install chromium`. `uv run workctx doctor` shows the expected location |
| `Playwright not installed` | Run `uv sync --extra playwright && uv run playwright install chromium` |
| The output folder holds far fewer files than the index/`PROJECT_BRIEF.md` lists | The cloud client (OneDrive) reset or emptied the folder. Run `uv run workctx verify` to see the gap; the daemon notices within hours and every sync re-fetches missing documents automatically (large mailboxes take a while: mail is throttled by Microsoft) |
| `Lock file stale` | Another sync crashed. Delete `run.lock` from the state directory |
| `zsh: command not found: workctx` | Plain `workctx` only exists after `uv run workctx install-service` (it installs a launcher in `~/.local/bin`; that folder must be on your PATH) - or use `uv run workctx ...` inside the repo clone. See [How to run `workctx`](#how-to-run-workctx) |
| `Config file not found` / `Multiple YAML configs` | Pass `--config FILE`, set `WORKCTX_CONFIG`, or run from the folder holding `workctx.yaml`. `workctx sources` prints the config in use |
| `Daemon not running` | Run `uv run workctx service-status`, then `uv run workctx install-service` to reinstall |
| `Operation timed out (os error 60)` | OneDrive/cloud storage isn't serving files. Restart the OneDrive app. Use `workctx-relogin` (which bypasses OneDrive) instead of `uv run` |
| OneDrive crashes repeatedly | Long output paths (>400 chars) crash OneDrive. Run `uv run workctx install-service` to rebuild with path clamping, then sync |
| First sync is slow | Normal — it downloads everything. Check progress bars for ETA. Subsequent syncs are fast. |
| `No results` from search | Run `uv run workctx reindex` to rebuild the search index |
| Telegram spam on failures | Upgrade — the daemon now deduplicates notifications (same failure won't re-notify for 6h) |

**Where are state files and logs?**

| Platform | Default path |
|---|---|
| macOS | `~/Library/Application Support/WorkContextMirror/<project-id>/` |
| Windows | `%LOCALAPPDATA%\WorkContextMirror\<project-id>\` |
| Linux | `~/.local/share/WorkContextMirror/<project-id>/` |

You can override this with `state_dir` in your config.

---

## Security

- Secrets (tokens, passwords) are stored in your **OS credential store**
  (Keychain on macOS, Credential Locker on Windows, Secret Service on Linux)
  — never in config files, never in logs
- Environment variable fallback: `my-jira-pat` is looked up as `MY_JIRA_PAT`
- All processing happens **locally on your machine** — no content is
  sent to any external service
- MCP content is fetched by *your* agent with *its* permissions and stored as read-only
  snapshots; the daemon holds no MCP credentials (see [MCP Sources](#mcp-sources-figma-and-others))
- Source systems are accessed **read-only** — the tool never creates,
  modifies, or deletes anything in Confluence, Jira, SharePoint, Teams,
  Outlook or Slack
- Email, calendar, Slack and Teams chats use the **session your browser already has**:
  short-lived tokens are read from the browser profile into memory for the
  run, are sent only to your own Outlook / Slack / Teams host (https, no redirects, host allow-list),
  and are never written to disk or logs
- A log filter prevents secrets from appearing in log files

> **Heads up:** Synchronising organisational information to a locally
> controlled directory may be subject to your employer's information
> governance policies. Check before you set this up on work content.

---

## Development

```bash
uv sync --extra dev
uv run pytest                    # 975 tests
uv run ruff check src/ tests/   # lint
uv run ruff format src/ tests/  # format
```

Contributions welcome. Please open an issue or pull request.

---

## License

MIT
