# Connecting MCP clients

The server speaks two transports:

| Transport | Who is the caller | Permissions |
|---|---|---|
| **stdio** | the local user who started it | `SAV_STDIO_ROLE`: `viewer` (read), `agent` (read + write) or `admin` |
| **Streamable HTTP** `http://127.0.0.1:8100/mcp` | the holder of a bearer token | the token's role, see `sav-mcp tokens create` |

Postgres must be running first: `docker compose up -d postgres`, then `uv run sav-mcp db init`
(it migrates, and seeds only if the database is empty).

The server reads `.env` from its working directory. MCP clients start it from elsewhere, so the
snippets below pass the settings through `env`.

## Claude Desktop (stdio)

Edit `%APPDATA%\Claude\claude_desktop_config.json` (Windows) or
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), then restart Claude
Desktop.

From a clone, with `uv run`:

```json
{
  "mcpServers": {
    "sav": {
      "command": "uv",
      "args": ["--directory", "C:\\path\\to\\sav-mcp", "run", "sav-mcp", "serve"],
      "env": {
        "SAV_DATABASE_URL": "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav",
        "SAV_TODAY": "2026-12-15",
        "SAV_STDIO_ROLE": "viewer"
      }
    }
  }
}
```

Without a clone, with `uvx` straight from GitHub:

```json
{
  "mcpServers": {
    "sav": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ramifourati922-ux/MCP-server-for-e-commerce-operations-after-sales-SAV-", "sav-mcp", "serve"],
      "env": {
        "SAV_DATABASE_URL": "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav",
        "SAV_TODAY": "2026-12-15",
        "SAV_STDIO_ROLE": "agent"
      }
    }
  }
}
```

Start with `viewer`: Claude then only sees the read tools. With `agent`, it also sees the write
tools. Claude Desktop shows its approval dialog before each call, and `issue_refund` asks you
again through MCP elicitation ("Approve a refund of X TND?").

## Claude Code

stdio, for this project only (`--scope project` writes `.mcp.json` instead):

```bash
claude mcp add sav \
  --env SAV_DATABASE_URL=postgresql+psycopg://sav:sav@127.0.0.1:5434/sav \
  --env SAV_TODAY=2026-12-15 --env SAV_STDIO_ROLE=agent \
  -- uv --directory "/path/to/sav-mcp" run sav-mcp serve
```

or from GitHub:

```bash
claude mcp add sav --env SAV_STDIO_ROLE=viewer \
  -- uvx --from git+https://github.com/ramifourati922-ux/MCP-server-for-e-commerce-operations-after-sales-SAV- sav-mcp serve
```

Streamable HTTP, against `docker compose up -d` (keep the token in an environment variable, not
in the command history):

```bash
claude mcp add --transport http sav http://127.0.0.1:8100/mcp \
  --header "Authorization: Bearer $SAV_TOKEN"
```

Check with `claude mcp list`, or `/mcp` inside a session.

## Tokens for HTTP

```bash
uv run sav-mcp tokens create --subject dashboard --role viewer   # read tools only
uv run sav-mcp tokens create --subject sav-bot  --role agent     # + write tools, refunds ≤ 500 TND
```

The token is printed once; `tokens.json` keeps only its SHA-256. Running `create` again for the
same subject replaces the token. The server reloads the file when it changes. docker-compose
mounts `./tokens.json` read-only into the container.

## MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

- **stdio:** command `uv`, arguments `--directory /path/to/sav-mcp run sav-mcp serve`, and the
  environment variables above.
- **HTTP:** transport *Streamable HTTP*, URL `http://127.0.0.1:8100/mcp`, and an
  `Authorization: Bearer …` header. The Inspector runs on `http://127.0.0.1:6274`, the only
  origin in the default CORS list (`SAV_CORS_ORIGINS`). Open it on 127.0.0.1, not on a host
  name, or the browser's origin will not match.

Things to try: list the tools with a viewer token and then an agent token (the write tools
appear), read `policy://refunds`, open the `order://ORD-0050001` template, run the
`triage_ticket` prompt on `TCK-003001` (its customer note contains a prompt injection), and call
`issue_refund` with `dry_run: true`.

## The demo agent

```bash
uv run python -m client.chat                     # starts the server over stdio
uv run python -m client.chat --http http://127.0.0.1:8100/mcp --token-file my.token
```

It needs `GEMINI_API_KEY` in the environment. `LLM_MODEL` selects any LiteLLM model (default
`gemini/gemini-3-flash-preview`), and `AGENT_TOOL_MODE=json` switches to prompt-based tool calls for
models without native function calling.
