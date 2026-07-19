# Agent Integration

waiting-on is designed to be called by tools and agents, not manually edited.

## Claude Desktop / Claude Code MCP

Add a server entry like this after installing waiting-on:

```json
{
  "mcpServers": {
    "waiting-on": {
      "command": "python3",
      "args": ["-m", "waiting_on.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/waiting-on/src"
      }
    }
  }
}
```

For an editable install, this can become:

```json
{
  "mcpServers": {
    "waiting-on": {
      "command": "waiting-on-mcp"
    }
  }
}
```

## Codex / Harness / Pi

Prefer the checked-in launcher for shell-capable agents. It requires Python
3.11+ and automatically prefers newer CPython executables such as
`python3.14`. Set `WAITING_ON_PYTHON` when an agent needs a pinned runtime.

```bash
/path/to/waiting-on/bin/waiting-on health
/path/to/waiting-on/bin/waiting-on refresh --account all --days 30
/path/to/waiting-on/bin/waiting-on list --ball me
/path/to/waiting-on/bin/waiting-on list --ball them
/path/to/waiting-on/bin/waiting-on show THREAD_KEY
/path/to/waiting-on/bin/waiting-on export --format jsonl
```

Pinned-runtime example:

```bash
WAITING_ON_PYTHON=/opt/homebrew/bin/python3.14 /path/to/waiting-on/bin/waiting-on health
```

Use `waiting-on reset --yes` only when intentionally clearing local
waiting-on state. It never touches Gmail.

## Work

Use one of these read-only integration paths:

- `waiting-on export --format jsonl`
- `waiting-on export --format sqlite`
- MCP tool `waiting_on_export`

Do not let downstream systems write directly into `waiting-on.sqlite`.

## Draft Safety

`waiting-on draft THREAD_KEY` creates a local draft record and prints a draft
preview only.

`waiting-on draft THREAD_KEY --create-gmail-draft` creates a Gmail draft
through Gmail_multi. It still never sends.
