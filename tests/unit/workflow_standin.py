"""A small stand-in for workflow-tool's callback mode, for the plugin tests.

It speaks the same JSON-lines protocol as the real tool (``--callback``): the
ToolRequest on line 1, ``{"call": ...}`` lines out, ``{"id", "result"}`` lines
in, ``{"done": ToolResponse}`` last. It interprets only straight-line plans
with branches (no map, spawn or subflow) on a virtual clock. The real tool
runs the full simulator; this exists so the Python side of the protocol is
tested in CI without a native binary. Standard library only.
"""

import base64
import json
import sys

CATALOG_RESPONSE = None  # replaced by the installer with the canonical catalog response


def out(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stdout.flush()


def pointer(doc, ptr):
    if ptr == "":
        return doc
    for part in ptr[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


class Interp:
    def __init__(self, package, case, suite_id):
        self.m = package["manifest"]
        blob = package["blobs"][self.m["plan"]["sha256"]]
        self.plan = json.loads(base64.b64decode(blob))
        self.case = case
        self.suite_id = suite_id
        self.start = case["clock_ms"]
        self.now = self.start
        self.env = {"input": case["inputs"], "config": case["config"], "trigger": case.get("trigger", {"kind": "manual"})}
        self.steps = []
        self.seq = 0
        self.events = [
            dict(o, when=self.start + o["offset_ms"]) for o in case.get("observations", []) if o["kind"] == "event"
        ]

    def value(self, v):
        if "literal" in v:
            return v["literal"]
        if "ref" in v:
            return pointer(self.env[v["ref"]], v["pointer"])
        args = [self.value(a) for a in v["args"]]
        if v["op"] == "object":
            return {args[i]: args[i + 1] for i in range(0, len(args), 2)}
        if v["op"] == "array":
            return args
        raise ValueError("unsupported op " + v["op"])

    def call(self, kind, at, **fields):
        self.seq += 1
        out({"call": kind, "id": self.seq, "at": at, "now_ms": self.now, **fields})
        reply = json.loads(sys.stdin.readline())
        assert reply["id"] == self.seq, reply
        if "error" in reply:
            raise Abort(reply["error"])
        return reply

    def trace(self, at, state, **extra):
        t = {"at": at, "state": state, "clock_ms": self.now, "deadline_ms": extra.pop("deadline_ms", 0)}
        t.update({k: v for k, v in extra.items() if v is not None})
        self.steps.append(t)

    def run(self):
        nodes = {n["id"]: n for n in self.plan["nodes"]}
        node_id = self.plan["entry"]
        while node_id:
            n = nodes[node_id]
            w = n.get("with", {})
            use = n["use"]
            nxt = n.get("next", {}).get("next")
            attempt = 1
            while True:
                at = {"step_id": n["id"], "path": [], "attempt": attempt}
                deadline = self.now + n.get("timeout_seconds", 0) * 1000
                state, output, branch, intent = "completed", None, None, None
                if use == "value":
                    output = self.value(w["value"])
                elif use == "branch":
                    branch = "then" if self.value(w["condition"]) else "else"
                    nxt = n["next"][branch]
                elif use == "intent":
                    intent = {k: self.value(v) for k, v in w.items()}
                    output = intent
                elif use == "return":
                    self.trace(at, "completed", output=self.value(w["value"]))
                    return "completed", self.value(w["value"])
                else:
                    try:
                        reply = self.dispatch(use, n, w, at, deadline)
                    except (KeyError, IndexError, TypeError):
                        # An operand that does not resolve fails the step, as in the simulator.
                        reply = {"result": {"status": "failed", "code": "invalid_value"}}
                    result = reply["result"]
                    if result["status"] == "ok":
                        output = result["value"]
                        if use == "approval" and output is not True:
                            state = "denied"
                    else:
                        state = "timed_out" if result["status"] == "timed_out" else "failed"
                self.env[n["id"]] = output
                self.trace(at, state, output=output, branch=branch, intent=intent, deadline_ms=deadline)
                if state == "failed" and "retry" in n and attempt < n["retry"]["max_attempts"]:
                    on = n["retry"].get("on", ["lost"])
                    if use != "python" or "exception" in on:
                        self.now += min(60, n["retry"]["backoff_s"] * 2 ** (attempt - 1)) * 1000
                        attempt += 1
                        continue
                break
            if state != "completed":
                return state, None
            node_id = nxt
        return "completed", self.value(self.plan["returns"])

    def dispatch(self, use, n, w, at, deadline):
        if use == "python":
            alias = n["activity"]
            return self.call(
                "activity", at, alias=alias, entry=self.m["activities"][alias]["entry"],
                input=self.value(w["input"]), seed=self.case["seed"],
            )
        if use == "read":
            alias = w["alias"]["literal"]
            op = self.m["capabilities"]["reads"].get(alias, {}).get("operation", alias)
            return self.call("read", at, alias=alias, op=op, request=self.value(w["args"]))
        if use in ("effect", "approval"):
            intent = self.value(w["intent"])
            return self.call(use, at, op=intent["operation"], request=intent)
        if use == "signal":
            name = w["name"]["literal"]
            reply = self.call("signal", at, name=name, deadline_ms=deadline)
            if "at_ms" in reply:
                if reply["at_ms"] > deadline:
                    return {"result": {"status": "timed_out"}}
                self.now = max(self.now, reply["at_ms"])
            return reply
        if use == "table_read":
            return self.call("table_read", at, keys=self.value(w["keys"]))
        if use == "table_write":
            return self.call("table_write", at, ops=self.value(w["ops"]))
        if use == "collect":
            if not self.env["trigger"].get("key"):
                return {"result": {"status": "ok", "value": []}}
            limit = self.value(w["max_items"])
            until = self.value(w["until_ms"]) if "until_ms" in w else None
            if until is not None:
                due = [e for e in self.events if e["when"] <= until]
                flush = next((e["when"] for e in due if e.get("flush")), None)
                if len(due) >= limit:
                    self.now = max(self.now, due[limit - 1]["when"])
                elif flush is not None:
                    self.now = max(self.now, flush)
                else:
                    self.now = max(self.now, min(until, deadline))
            taken = [e for e in self.events if e["when"] <= self.now][:limit]
            self.events = [e for e in self.events if e not in taken]
            return {"result": {"status": "ok", "value": [e["value"] for e in taken]}}
        raise ValueError("unsupported node " + use)


class Abort(Exception):
    pass


def main():
    if "--callback" not in sys.argv:
        req = json.load(sys.stdin)
        if req["command"] == "catalog":
            print(CATALOG_RESPONSE)
            return
        print(json.dumps({"version": 1, "ok": False, "diagnostics": [
            {"code": "invalid", "severity": "error", "message": "stand-in supports catalog only"}]}))
        sys.exit(4)
    req = json.loads(sys.stdin.readline())
    package = req["package"]
    suite = req.get("suite")
    if suite is None:
        suite = json.loads(base64.b64decode(package["blobs"][package["manifest"]["suite"]["sha256"]]))
    suite_id, _, case_id = req["case"].partition("/")
    case = next(c for s in suite["suites"] if s["id"] == suite_id for c in s["cases"] if c["id"] == case_id)
    interp = Interp(package, case, suite_id)
    try:
        state, output = interp.run()
    except Abort as exc:
        out({"done": {"version": 1, "ok": False, "diagnostics": [
            {"code": exc.args[0]["code"], "severity": "error", "message": exc.args[0]["message"]}]}})
        return
    report = {
        "suite_id": suite_id, "case_id": case_id, "state": state, "passed": state == case["expect"]["state"],
        "clock_ms": interp.now, "steps": interp.steps, "issues": [],
    }
    if output is not None:
        report["output"] = output
    out({"done": {"version": 1, "ok": report["passed"], "diagnostics": [] if report["passed"] else [
        {"code": "test_failed", "severity": "error", "message": "case did not reach its expected state"}],
        "reports": [report]}})


if __name__ == "__main__":
    main()
