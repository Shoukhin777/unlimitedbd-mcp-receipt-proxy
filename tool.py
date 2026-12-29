"""Put durable receipts in front of any stdio MCP server.

Usage: python tool.py --db receipts.db -- COMMAND [ARG ...]

Every tools/call is written to SQLite before it is sent. If the client loses the answer, it can ask
for it again by ID instead of running the tool a second time. Created and owned by Shoukhin."""
import argparse, hashlib, json, sqlite3, subprocess, sys, threading, time, uuid

ID_ARG = "receipt_id"
STATUS_TOOL = "receipt_status"
STATES = ("running", "succeeded", "failed", "outcome_unknown", "rejected")
UNKNOWN = "The tool may or may not have run. Check its effect before you repeat it."


class Store:
    """One row per call. A second process cannot open the same file."""

    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=2)
        try:
            self.db.execute("pragma locking_mode=exclusive")
            self.db.execute("pragma synchronous=full")
            self.db.execute("begin exclusive")
        except sqlite3.OperationalError:
            self.db.close()
            raise
        self.db.execute("create table if not exists receipts(id text primary key, signature text not null,"
                        " tool text not null, read_only integer not null, state text not null,"
                        " result text, created real not null, finished real)")
        self.db.execute("commit")
        self.interrupted()

    def interrupted(self):
        """Calls still open when the server or the proxy stopped. A read-only call did no harm; others are unknown."""
        with self.lock:
            self.db.execute("update receipts set state=case when read_only then 'failed' else 'outcome_unknown' end,"
                            " finished=? where state='running'", (time.time(),))

    def get(self, rid):
        with self.lock:
            row = self.db.execute("select signature,tool,state,result from receipts where id=?", (rid,)).fetchone()
        return row and {"signature": row[0], "tool": row[1], "state": row[2], "result": row[3] and json.loads(row[3])}

    def add(self, rid, signature, tool, read_only, state="running"):
        with self.lock:
            self.db.execute("insert into receipts values(?,?,?,?,?,null,?,null)",
                            (rid, signature, tool, int(read_only), state, time.time()))

    def finish(self, rid, state, result):
        with self.lock:
            self.db.execute("update receipts set state=?,result=?,finished=? where id=? and state='running'",
                            (state, json.dumps(result), time.time(), rid))

    def running(self):
        with self.lock:
            return self.db.execute("select count(*) from receipts where state='running'").fetchone()[0]

    def close(self):
        with self.lock:
            self.db.close()


def signature(tool, arguments):
    text = json.dumps([tool, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()


def failure(text):
    return {"isError": True, "content": [{"type": "text", "text": text}]}


def render(rid, receipt):
    """The tool's own result with the receipt added as a last text item."""
    state = receipt["state"]
    result = dict(receipt["result"] or {})
    note = {"receipt_id": rid, "status": state}
    if state == "running":
        note["next"] = f"Call {STATUS_TOOL} with this receipt_id. Do not repeat the call."
    if state == "outcome_unknown":
        note["message"] = UNKNOWN
    if state == "rejected":
        note["message"] = "Too many calls were running. This one was not sent. Use a new receipt_id to try again."
    result["content"] = list(result.get("content") or []) + [{"type": "text", "text": json.dumps(note)}]
    if state != "succeeded" and state != "running":
        result["isError"] = True
    return result


def add_receipts(tools, last_page):
    """Offer the optional ID on every tool, and the status tool once."""
    out = []
    for tool in tools:
        tool = json.loads(json.dumps(tool))
        schema = tool.setdefault("inputSchema", {"type": "object"})
        schema.setdefault("properties", {})[ID_ARG] = {
            "type": "string", "description": "Optional UUID for this call. Reuse it only to fetch the same call's result."}
        out.append(tool)
    if last_page:
        out.append({"name": STATUS_TOOL, "description": "Read the saved result of an earlier call. Never runs anything.",
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {"type": "object", "properties": {ID_ARG: {"type": "string"}}, "required": [ID_ARG]}})
    return out


class Proxy:
    def __init__(self, store, to_server, to_client, wait=20.0, limit=16):
        self.store, self.wait, self.limit = store, wait, limit
        self._server, self._client = to_server, to_client
        self.lock = threading.RLock()
        self.lists, self.calls, self.done, self.read_only = set(), {}, {}, {}
        self.closed = False

    def reply(self, ident, result):
        self._client({"jsonrpc": "2.0", "id": ident, "result": result})

    # client -> server
    def from_client(self, message):
        method = message.get("method")
        if method == "tools/list" and "id" in message:
            with self.lock:
                self.lists.add(json.dumps(message["id"]))
        elif method == "tools/call" and "id" in message:
            return self.call(message)
        elif method == "notifications/cancelled":
            target = json.dumps((message.get("params") or {}).get("requestId"))
            with self.lock:
                rid = next((r for r, i in self.calls.items() if i == target), None)
            if rid:
                message = {**message, "params": {**message["params"], "requestId": "receipt:" + rid}}
        self._server(message)

    def call(self, message):
        ident, params = message["id"], dict(message.get("params") or {})
        tool, arguments = params.get("name"), dict(params.get("arguments") or {})
        given = arguments.pop(ID_ARG, None)
        try:
            rid = str(uuid.UUID(given)) if given is not None else str(uuid.uuid4())
        except (ValueError, TypeError, AttributeError):
            return self.reply(ident, failure(ID_ARG + " must be a UUID. Nothing was sent."))
        if tool == STATUS_TOOL:
            found = self.store.get(rid) if given is not None else None
            return self.reply(ident, render(rid, found) if found else failure("No receipt with this ID."))
        sig = signature(tool, arguments)
        with self.lock:
            found = self.store.get(rid)
            if found:
                if found["signature"] != sig:
                    return self.reply(ident, failure("This receipt_id belongs to a different call. Nothing was sent."))
                return self.reply(ident, render(rid, found))
            if self.closed or self.store.running() >= self.limit:
                self.store.add(rid, sig, str(tool), True, "rejected")
                return self.reply(ident, render(rid, self.store.get(rid)))
            self.store.add(rid, sig, str(tool), self.read_only.get(tool, False))
            event = self.done[rid] = threading.Event()
            self.calls[rid] = json.dumps(ident)
        params["arguments"] = arguments
        try:
            self._server({**message, "id": "receipt:" + rid, "params": params})
        except OSError:
            self.server_gone()

        def answer():
            event.wait(self.wait)
            with self.lock:
                self.calls.pop(rid, None)
            self.reply(ident, render(rid, self.store.get(rid)))
        threading.Thread(target=answer, daemon=True).start()

    # server -> client
    def from_server(self, message):
        ident = message.get("id")
        if "method" not in message and isinstance(ident, str) and ident.startswith("receipt:"):
            rid = ident[8:]
            if "error" in message:
                state, result = "failed", failure("Tool error: " + json.dumps(message["error"])[:2000])
            else:
                result = message.get("result") or {}
                state = "failed" if result.get("isError") else "succeeded"
            self.store.finish(rid, state, result)
            with self.lock:
                event = self.done.pop(rid, None)
            if event:
                event.set()
            return
        if "method" not in message and "result" in message:
            with self.lock:
                listed = json.dumps(ident) in self.lists
                self.lists.discard(json.dumps(ident))
            if listed and isinstance(message["result"].get("tools"), list):
                tools = message["result"]["tools"]
                for tool in tools:
                    self.read_only[tool.get("name")] = (tool.get("annotations") or {}).get("readOnlyHint") is True
                message = {**message, "result": {**message["result"],
                                                 "tools": add_receipts(tools, not message["result"].get("nextCursor"))}}
        self._client(message)

    def server_gone(self):
        with self.lock:
            self.closed = True
            self.store.interrupted()
            for event in self.done.values():
                event.set()
            self.done.clear()


def pump(stream, handle):
    for line in stream:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            print("ignored a line that is not JSON", file=sys.stderr)
            continue
        if isinstance(message, dict):
            handle(message)


def writer(stream):
    lock = threading.Lock()

    def write(message):
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        with lock:
            stream.write(data)
            stream.flush()
    return write


def main(argv=None):
    p = argparse.ArgumentParser(description="Durable receipts for a stdio MCP server")
    p.add_argument("--db", required=True, help="SQLite file for receipts")
    p.add_argument("--wait", type=float, default=20.0, help="seconds to wait before answering 'running'")
    p.add_argument("--limit", type=int, default=16, help="calls allowed at the same time")
    p.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not command:
        p.error("give the MCP server command after --")
    try:
        store = Store(a.db)
    except sqlite3.OperationalError:
        print("the receipt file is in use by another proxy", file=sys.stderr)
        return 2
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    proxy = Proxy(store, writer(child.stdin), writer(sys.stdout.buffer), a.wait, a.limit)

    def read_server():
        pump(child.stdout, proxy.from_server)
        proxy.server_gone()
    reader = threading.Thread(target=read_server, daemon=True)
    reader.start()
    try:
        pump(sys.stdin.buffer, proxy.from_client)
    except OSError:
        pass
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.terminate()
    reader.join(5)
    time.sleep(0.2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
