import json, subprocess, sys, tempfile, time, unittest, uuid
from pathlib import Path
import tool

HERE = Path(__file__).resolve().parent


class Client:
    def __init__(self, folder, *options):
        self.log = Path(folder) / "ran.log"
        self.p = subprocess.Popen([sys.executable, str(HERE / "tool.py"), "--db", str(Path(folder) / "r.db"), *options, "--",
                                   sys.executable, str(HERE / "example_server.py"), str(self.log)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.n = 0
        self.early = {}

    def send(self, method, params):
        self.n += 1
        self.p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n").encode())
        self.p.stdin.flush()
        return self.n

    def receive(self, n):
        while n not in self.early:
            line = self.p.stdout.readline()
            if not line:
                raise AssertionError("proxy closed")
            m = json.loads(line)
            self.early[m["id"]] = m["result"]
        return self.early.pop(n)

    def call(self, name, rid=None, **args):
        if rid:
            args["receipt_id"] = rid
        return self.receive(self.send("tools/call", {"name": name, "arguments": args}))

    def ran(self):
        return self.log.read_text().split() if self.log.exists() else []

    def close(self):
        self.p.stdin.close()
        self.p.wait(20)
        self.p.stdout.close()


def note(result):
    return json.loads(result["content"][-1]["text"])


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def client(self, *options):
        c = Client(self.dir.name, *options)
        self.addCleanup(lambda: c.p.poll() is None and c.close())
        return c

    def test_tools_get_the_optional_id_and_a_status_tool(self):
        c = self.client()
        tools = c.receive(c.send("tools/list", {}))["tools"]
        self.assertEqual(tools[-1]["name"], "receipt_status")
        self.assertIn("receipt_id", tools[0]["inputSchema"]["properties"])

    def test_same_id_never_runs_twice(self):
        c, rid = self.client(), str(uuid.uuid4())
        first, second = c.call("write", rid, a=1), c.call("write", rid, a=1)
        self.assertEqual(first, second)
        self.assertEqual(json.loads(first["content"][0]["text"]), {"a": 1})  # the ID is not passed to the tool
        self.assertEqual(c.ran(), ["write"])

    def test_same_id_with_other_arguments_is_refused(self):
        c, rid = self.client(), str(uuid.uuid4())
        c.call("write", rid, a=1)
        self.assertTrue(c.call("write", rid, a=2)["isError"])
        self.assertEqual(c.ran(), ["write"])

    def test_slow_call_answers_running_then_the_result(self):
        c, rid = self.client("--wait", "0.2"), str(uuid.uuid4())
        self.assertEqual(note(c.call("slow", rid, seconds=1))["status"], "running")
        for _ in range(50):
            r = c.call("receipt_status", rid)
            if note(r)["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(note(r)["status"], "succeeded")
        self.assertEqual(c.ran(), ["slow"])

    def test_receipt_survives_a_restart(self):
        rid = str(uuid.uuid4())
        c = self.client()
        c.call("write", rid, a=1)
        c.close()
        c = self.client()
        self.assertEqual(note(c.call("write", rid, a=1))["status"], "succeeded")
        self.assertEqual(c.ran(), ["write"])

    def test_server_crash_marks_the_outcome_unknown(self):
        c, rid = self.client(), str(uuid.uuid4())
        r = c.call("die", rid)
        self.assertTrue(r["isError"])
        self.assertEqual(note(r)["status"], "outcome_unknown")
        self.assertEqual(note(c.call("write"))["status"], "rejected")

    def test_protocol_error_is_a_failure(self):
        self.assertEqual(note(self.client().call("broken"))["status"], "failed")

    def test_calls_over_the_limit_are_not_sent(self):
        c = self.client("--limit", "2", "--wait", "3")
        ids = [c.send("tools/call", {"name": "slow", "arguments": {"seconds": 1, "n": i}}) for i in range(5)]
        got = [note(c.receive(i))["status"] for i in ids]
        self.assertEqual(sorted(got), ["rejected"] * 3 + ["succeeded"] * 2)
        self.assertEqual(len(c.ran()), 2)

    def test_many_parallel_calls_all_get_an_answer(self):
        c = self.client("--limit", "60")
        ids = [c.send("tools/call", {"name": "look", "arguments": {"n": i}}) for i in range(50)]
        for i, ident in enumerate(ids):
            self.assertEqual(json.loads(c.receive(ident)["content"][0]["text"]), {"n": i})

    def test_bad_id_and_unknown_receipt(self):
        c = self.client()
        self.assertTrue(c.call("write", "not-a-uuid")["isError"])
        self.assertTrue(c.call("receipt_status", str(uuid.uuid4()))["isError"])
        self.assertEqual(c.ran(), [])


class StoreTest(unittest.TestCase):
    def test_interrupted_calls_and_second_opener(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "r.db")
            s = tool.Store(path)
            s.add("a", "x", "t", True)
            s.add("b", "x", "t", False)
            with self.assertRaises(tool.sqlite3.OperationalError):
                tool.Store(path)
            s.close()
            s = tool.Store(path)
            self.assertEqual((s.get("a")["state"], s.get("b")["state"]), ("failed", "outcome_unknown"))
            s.close()


if __name__ == "__main__":
    unittest.main()
