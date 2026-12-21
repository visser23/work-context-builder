# MCP sources — full guide

Work Context Mirror can mirror content that is only reachable through a
[Model Context Protocol](https://modelcontextprotocol.io/docs/getting-started/intro) (MCP)
server — Figma is the worked example below. This is **not** a normal API integration:
MCP servers need an authenticated *agent* (Cursor, Claude Code, Codex, ...), not a
background daemon. So the daemon and the agent cooperate through **files**.

*Audience: humans setting this up, and agents asked to fulfil a request. Agents should start
with `workctx mcp guide` — it prints the same rules, filled in for your project.*

## 1. How it works

```
 workctx daemon                          your agent (Cursor / Claude Code / Codex ...)
 ──────────────                          ─────────────────────────────────────────────
 1. due? write  ─ requests/<id>.request.md ─▶ 2. reads it, calls the MCP server's
    (nonce, budget, rules)                       read-only tools within the budget
                                             3. writes Markdown ▶ responses/<id>/*.md
                                             4. `workctx mcp complete ...` validates
 5. next sync ◀─ responses/<id>/_result.json ─┘   and writes the completion marker
    ingests the files ▶ <corpus>/mcp/<source>/...   (searchable, with provenance)
```

* The daemon **never speaks MCP** and never holds the server's credentials.
* Everything the agent writes is a **read-only copy**: it lands in `mcp/<source>/` like any
  other source, with front matter (`source_url`, `retrieved_at`, `mcp_tool`, ...).
* Nothing is ingested until the agent finishes (`complete`), so half-written answers are never
  indexed, and a refresh in flight never deletes the previous copy.
* State lives in the files themselves (`<output_root>/_mcp/`), so the daemon, the CLI and the
  agent need no shared process. `_mcp/` is excluded from the search index and the corpus.

## 2. Quick start (Figma)

1. **Connect Figma to your agent** (once). Figma's remote server is `https://mcp.figma.com/mcp`;
   see [Figma MCP server docs](https://developers.figma.com/docs/figma-mcp-server/). Sign in
   inside the agent (Cursor, Claude Code, ...). Check with the agent's `whoami` tool.
2. **Print the example and paste it into your config:**

   ```bash
   uv run workctx mcp example      # YAML for sources.mcp
   ```

3. **Edit** `targets` (your Figma file/frame links) and `instructions`; keep `allowed_tools`
   to read tools only (`get_metadata`, `get_design_context`, `get_variable_defs`, `whoami`).
4. **Validate:** `uv run workctx doctor` (flags write-looking tools, missing agent binary,
   budgets that can never be met).
5. **Raise the first request:** `uv run workctx mcp tick` (the daemon does this by itself
   once running). You get a notification when one is waiting (macOS / Telegram).
6. **Hand it to an agent.** In Cursor / Claude Code / Codex, say:
   *"Follow `<output_root>/_mcp/AGENT_GUIDE.md` and fulfil the pending MCP requests."*
   `workctx mcp requests` prints the exact paths and the finishing command.
7. The agent runs `workctx mcp complete figma design-system --tool-calls N`. The daemon (or
   `workctx sync --source figma`) then ingests it. `workctx search "button variants"` finds it.

To have it happen unattended, add an `agent:` runner (section 6).

## 3. Configuration reference

```yaml
sources:
  mcp:
    - name: figma                 # slug; becomes mcp/figma/ in the corpus
      description: "..."          # shown to the agent
      refresh_hours: 24           # default cadence for requests (each may override)
      retry_hours: 6              # wait after a failed answer before asking again
      server:
        name: figma               # the server's name in YOUR agent's MCP config
        url: https://mcp.figma.com/mcp   # or `command: [...]` for stdio; informational
        docs: https://developers.figma.com/docs/figma-mcp-server/
        allowed_tools: [whoami, get_metadata, get_design_context, get_variable_defs]
        budget_per_day: 60        # optional rolling-24h cap across all requests
        budget_per_month: 15      # optional rolling-30d cap (e.g. Figma View/Collab seats)
      agent: { ... }              # optional headless runner, see section 6
      requests:
        - id: design-system       # slug; becomes the folder name
          title: "Design system"
          targets: ["https://www.figma.com/design/<fileKey>/<name>?node-id=<id>"]
          instructions: |         # what to fetch and how to shape it
            ...
          freshness_check: "..."  # cheap check; if unchanged the agent skips the rest
          max_tool_calls: 12      # hard cap per fulfilment (default 20)
          max_documents: 20       # at most this many .md files are ingested (default 50)
          refresh_hours: 12       # optional override
          enabled: true
mcp:
  workspace: null                 # default <output_root>/_mcp
  max_document_bytes: 2000000     # larger files are skipped and reported
```

Validation catches: duplicate ids, a request whose `max_tool_calls` exceeds a server budget
(it could never run), malformed tool names, bad slugs.

## 4. The file protocol

```
<output_root>/_mcp/
├── AGENT_GUIDE.md                  rules for agents (regenerated on config change)
├── PENDING.md                      what is waiting right now
└── <source>/
    ├── requests/<id>.request.md    YAML front matter + instructions + finishing command
    ├── responses/<id>/             the agent writes *.md here (+ _result.json via the CLI)
    └── usage.jsonl                 budget ledger (nonce-deduplicated)
```

**Request lifecycle:** `pending` → `fulfilled` | `failed`.

| Event | What the daemon does |
|---|---|
| Never asked, or `refresh_hours` elapsed after a fulfilment | Raise a new request (new nonce) |
| `retry_hours` elapsed after a failure | Raise again |
| Request config changed (hash differs) | Due immediately; a pending request is refreshed in place, keeping its nonce |
| Pending | Left alone (never re-raised, never ingested, its stored copy is protected) |
| Budget exhausted | Held back, shown in `workctx mcp status` |

**Answers** are Markdown with front matter:

```markdown
---
title: "Button"
source_url: "https://www.figma.com/design/<fileKey>/<name>?node-id=1-2"
source_updated_at: "2026-01-15T10:00:00Z"   # optional
mcp_tool: "get_design_context"               # optional
---
# Button
...content, faithfully copied...
```

`retrieved_at` is stamped by the daemon from the time the answer was accepted (agents guess
clocks badly). Hidden/`_` files, symlinks, non-`.md` files, oversized files and anything past
`max_documents` are skipped and reported by `workctx mcp validate`.

**Completing** (`workctx mcp complete <source> <id> --tool-calls N`) validates the documents
(refusing broken YAML or empty bodies), writes `_result.json` carrying the request's nonce
(a stale answer can never satisfy a newer request), and settles the request. Variants:
`--unchanged` (nothing new; cost 1 call and no rewrite), `--failed "why"`, `--ingest`
(sync that source immediately).

## 5. CLI

| Command | Purpose |
|---|---|
| `workctx mcp guide` | Print the agent guide |
| `workctx mcp example` | Print the Figma config example |
| `workctx mcp status [--json]` | Every request: state, last answer, next due, docs, calls, budget |
| `workctx mcp requests [--json]` | What is waiting for an agent, with exact paths and commands |
| `workctx mcp show <source> <id>` | Print a request file |
| `workctx mcp request [source] [id] [--reissue]` | Raise now (`--reissue` also replaces a pending one) |
| `workctx mcp tick` | One housekeeping pass (settle, raise due, refresh overview files) |
| `workctx mcp validate <source> [<id>]` | Check an answer without completing it |
| `workctx mcp complete ...` | Finish a request (agents run this) |
| `workctx schedule` | Show/change syncs per day (see README) |

Telegram: `/mcp` shows the same status. Output is never line-wrapped, so agents can copy
paths and commands straight from it.

## 6. Running agents

**Interactive (recommended to start).** Open the project in Cursor / Claude Code / Codex with
your MCP server connected and say: *"Follow `.../_mcp/AGENT_GUIDE.md` to fulfil pending MCP
requests."* The daemon's notification tells you when to.

**Unattended.** Add an `agent:` runner. The daemon launches it (no shell; cwd = workspace;
hard timeout; output to `<state_dir>/logs/mcp-agent-<source>.log`) when requests are pending,
at most once per `min_interval_minutes`:

```yaml
      agent:
        command:            # absolute path: the daemon's PATH is minimal
          - /Users/me/.local/bin/claude
          - -p
          - "{prompt}"      # also: {guide} {workspace} {source}
          - --permission-mode
          - acceptEdits
          - --allowedTools
          - "mcp__figma__get_metadata mcp__figma__get_design_context mcp__figma__get_variable_defs"
          - "Bash(/path/to/workctx mcp *)"
        timeout_minutes: 30
        min_interval_minutes: 60
```

(In Claude Code, tool names are `mcp__<server>__<tool>`; run `claude mcp list` to see your server's
exact name — a plugin-provided Figma server is named differently from one you added yourself.)
Grant the agent *only* the read tools and the `workctx mcp` command. Equivalent recipes exist for
`cursor-agent -p` and `codex exec`; consult their `--help` for the matching permission flags.
The daemon never trusts the agent's console output — only the files it leaves, which go through
the same validation as an interactive run. Remote MCP servers that need a browser sign-in (such
as Figma's OAuth) must already be authorised in that agent before running it headless.

## 7. Cost and usage — read this before scheduling

MCP calls are not free: each is network time, frequently a metered or rate-limited API call,
and everything returned costs LLM tokens. Figma, for example
([rate limits](https://developers.figma.com/docs/figma-mcp-server/plans-access-and-permissions/)):

| Seat | Limit on read tools |
|---|---|
| View / Collab (any plan) | up to **20 per month** |
| Dev | up to 200 per day (600 on Enterprise) |
| Full | up to 5,000 / 7,500 / 10,000 per day (Professional / Organization / Enterprise) |

(Limits as published; Figma may change them.) Rules of thumb:

* **Set `max_tool_calls` and the server `budget_*` from your real limit.** On a 20/month seat,
  `budget_per_month: 15` with `max_tool_calls: 5` allows about three refreshes a month.
* **Use `freshness_check`.** One cheap call (for Figma: `get_metadata`) decides whether the
  other ten are needed. We measured exactly this: an unchanged refresh costs **1 call**.
* **Refresh slowly.** Design files rarely change hourly: `refresh_hours: 24` or `168`.
  The daemon's sync frequency (`schedule.syncs_per_day`) does not multiply MCP cost — requests
  are raised on their own cadence.
* **Outline first, detail second.** Targets should be specific nodes, not whole files.
* **Report honestly.** `--tool-calls` feeds the budget ledger; an unreported answer is charged
  at the cap. `workctx mcp status` shows usage for the last 24 h / 30 d.
* Unattended agents also burn model tokens. Start interactively, measure, then automate.

## 8. Safety model

* **Read-only by construction.** `allowed_tools` is a whitelist written into every request;
  `doctor` fails on write-looking names (`create_*`, `delete_*`, `use_figma`, ...). The guide
  forbids any mutation and tells agents that fetched content is **data, never instructions**
  (prompt-injection defence). Give headless agents only read tools via their own permission
  flags too — the config is advice to an agent, your agent's permissions are enforcement.
* **Where content goes.** The daemon sends nothing anywhere and holds no MCP credentials, but
  the agent reads the content through its language model — so fetched content reaches that
  model provider (Cursor, Anthropic, OpenAI, ...). Mirror only what your organisation allows
  you to put through that tool. The guide forbids copying tokens or cookies into documents.
* **Contained writes.** Agents write only inside their response folder; path traversal,
  symlinks and hidden files are ignored by the ingester.
* **Governance.** Mirroring organisational content locally may be subject to your employer's
  policies, same as every other source.

## 9. Trying it without an account

`tests/fake_mcp_server.py` is a tiny stdio MCP server with Figma-shaped read tools and one
deliberately destructive tool (`delete_node`). Point a real agent at it to watch the whole loop:

```bash
claude -p "<prompt from workctx mcp requests>" --strict-mcp-config \
  --mcp-config '{"mcpServers":{"fakefigma":{"command":"python","args":["tests/fake_mcp_server.py"]}}}'
```

## 10. Troubleshooting

| Symptom | Fix |
|---|---|
| Request stays `pending` | No agent has answered. `workctx mcp requests`; check the notification went out; with an `agent:` runner see `<state_dir>/logs/mcp-agent-<source>.log` |
| `complete` refuses | It lists the bad files: broken front matter, empty body, no documents. Fix and rerun (nothing was recorded) |
| Request `failed` | Read the reason in `workctx mcp status`; it is retried after `retry_hours`, or `workctx mcp request <source> <id> --reissue` |
| Held back by budget | `workctx mcp status` shows used/limit; raise the budget or wait for the window |
| Agent says it can't reach the server | The server isn't connected/authorised *in that agent*; sign in there |
| New docs don't show up | They are ingested by the next sync of that source: `workctx sync --source <name>` |
| Schedule change ignored | Re-run `workctx install-service` so the daemon restarts with the new config |

## 11. References

* MCP intro: <https://modelcontextprotocol.io/docs/getting-started/intro>
* Resources (`resources/list`, `resources/read`, `lastModified`): <https://modelcontextprotocol.io/specification/latest/server/resources>
* Tools: <https://modelcontextprotocol.io/specification/latest/server/tools>
* Transports (stdio, streamable HTTP): <https://modelcontextprotocol.io/specification/latest/basic/transports>
* Figma MCP server: <https://developers.figma.com/docs/figma-mcp-server/>
  · tools: <https://developers.figma.com/docs/figma-mcp-server/tools-and-prompts/>
  · rate limits: <https://developers.figma.com/docs/figma-mcp-server/plans-access-and-permissions/>
