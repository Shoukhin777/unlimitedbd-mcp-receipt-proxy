"""A tiny MCP server for the tests and the README example. It counts how often each tool really ran."""
import json, sys, threading, time
from pathlib import Path

LOG = Path(sys.argv[1]) if len(sys.argv) > 1 else None
lock = threading.Lock()


def send(message):
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def run(ident, params):
    name, args = params["name"], params.get("arguments", {})
    if LOG:
        with lock, LOG.open("a") as f:
            f.write(name + "\n")
    if name == "slow":
        time.sleep(args.get("seconds", 1))
    if name == "die":
        import os
        os._exit(3)
    if name == "broken":
        return send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "broken"}})
    send({"jsonrpc": "2.0", "id": ident, "result": {"content": [{"type": "text", "text": json.dumps(args, sort_keys=True)}]}})


TOOLS = [{"name": n, "inputSchema": {"type": "object"}} for n in ("write", "slow", "die", "broken")]
TOOLS.append({"name": "look", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}})
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        send({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": m["params"]["protocolVersion"],
              "capabilities": {"tools": {}}, "serverInfo": {"name": "example", "version": "1"}}})
    elif m.get("method") == "tools/list":
        send({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": TOOLS}})
    elif m.get("method") == "tools/call":
        threading.Thread(target=run, args=(m["id"], m["params"])).start()
