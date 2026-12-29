# MCP Receipt Proxy

Put durable receipts in front of any stdio MCP server, so a lost answer never means running a tool twice.

**Created and owned by Shoukhin.** Python 3.10 or later, standard library only.

An AI client calls a tool. The tool runs, but the answer gets lost: a timeout, a restart, a dropped connection. The client tries again, and now the message is sent twice or the file is written twice.

This proxy sits between the client and the server. It writes every `tools/call` to SQLite **before** it sends it. The client can then ask for the saved result instead of running the tool again.

## Usage

    python tool.py --db receipts.db -- npx -y @modelcontextprotocol/server-everything

In an MCP client configuration, use the proxy as the command:

```json
{
  "mcpServers": {
    "files": {
      "command": "python",
      "args": ["tool.py", "--db", "receipts.db", "--", "your-mcp-server", "--its-option"]
    }
  }
}
```

The server needs no change. The client sees the same tools with two additions:

- Every tool accepts an optional `receipt_id` (a UUID). The proxy removes it before the call reaches the server.
- A new tool, `receipt_status`, reads a saved result and never runs anything.

## What each status means

| Status | Meaning |
| --- | --- |
| `running` | Not finished after `--wait` seconds (default 20). Ask `receipt_status` later. |
| `succeeded`, `failed` | Finished. The same ID always returns this result. |
| `outcome_unknown` | The server or the proxy stopped in the middle of a tool that may change something. Check before you repeat it. |
| `rejected` | More than `--limit` calls were running (default 16). It was not sent. |

A tool counts as read-only when the server marks it with `readOnlyHint`. An interrupted read-only call is `failed`, because repeating it is harmless.

The same ID with different arguments is refused.

## Limits

stdio transport only. One proxy per receipt file. A tool that changed something before its server crashed is reported as unknown, because no proxy can know.

**What it touches:** Runs the MCP server command you give it and writes one SQLite file.

## Tests

    python -m unittest -v

The tests run on Linux and Windows with Python 3.10 and 3.13. They use made-up data and no outside service.

## License

MIT
