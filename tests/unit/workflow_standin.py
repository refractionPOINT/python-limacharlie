"""A small stand-in for workflow-tool's simulator, for the plugin tests.

It speaks the real tool's protocol (cmd/workflow-tool, ``--host callback``):
the ToolRequest on line 1, ``{"call": ...}`` lines out, one line in for each
(``{"result"}``, for a signal or an approval with ``by``, or ``{"fault"}``,
each with an optional ``offset_ms``, or ``{"missing": true}``) and ``{"response": ToolResponse}`` last. Without the
flag it answers a case from its own observations, as the build does, and
cannot run activities.

It interprets only what the loop projects next to it compile to: one scope, no
map or spawn, and child calls that a fake or a child in the request's files answers. This exists so the Python side is tested in
CI without a native binary; test_workflow_testing.py runs the same scenarios
through the real tool when one is installed. Standard library only.
"""

import base64
import hashlib
import json
import re
import sys

CATALOG_RESPONSE = None  # replaced by the installer with the canonical catalog response
LAST_OFFSET_MS = 2592000000
# Steps that concern other runs. Without an answer the tool's own rules decide.
STATE_STEPS = ("reference", "claim", "collect")
# What ends one check of a poll and says nothing of what it waits for.
ASKS_AGAIN = ("unknown", "not_sent", "send_window_passed", "destination_busy", "capacity_busy", "rate_limited")
# What a retry on "lost" is for: nobody answered a read, or the platform lost the attempt of an activity.
LOST = {"read": ("unknown", "not_sent", "send_window_passed"), "python": ("infrastructure", "lease_expired")}
# A question with a retry is also asked again after these.
ASK, ASK_AGAIN = "ai.ask@1", ("ai_unavailable", "ai_answer_invalid", "rate_limited")
INPUT_BYTES = 524288
EDGES = {"blocked": "denied", "timed_out": "timed_out"}
STATES = {"failed": "failed", "denied": "blocked", "timed_out": "timed_out", "unknown": "needs_resolution"}


class Stop(Exception):
    """Ends the run before its end, with a diagnostic code"""


def out(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stdout.flush()


def same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def pointer(doc, ptr):
    for part in ptr.split("/")[1:]:
        part = part.replace("~1", "/").replace("~0", "~")
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


def filled(text, value, quote=""):
    """A subject or a reason with its values. The real tool also cuts and cleans them, which no scenario here needs"""
    return re.sub(r"{([a-z._]+)}", lambda m: f"{quote}{value(m[1])}{quote}", text)


def answered(value, pointers):
    """The named members of a service's answer. One that it lacks is left out, and a refusal always has its status"""
    out = {"status": value["status"]} if "status" in value else {}
    for pointer in pointers:
        *path, last = pointer[1:].split("/")
        source, target = value, out
        for part in path:
            source = source.get(part, {}) if isinstance(source, dict) else {}
        if isinstance(source, dict) and last in source:
            for part in path:
                target = target.setdefault(part, {})
            target[last] = source[last]
    return out


def projected(doc, pointers):
    return {p[1:]: pointer(doc, p) for p in pointers}


class Callbacks:
    """Asks the driving process, one line each way"""

    def ask(self, kind, now, **fields):
        out({"call": kind, "now_ms": now, **fields})
        reply = json.loads(sys.stdin.readline())
        assert set(reply) - {"offset_ms", "by"} in ({"result"}, {"fault"}, {"missing"}), reply
        assert "by" not in reply or kind in ("signal", "approval") and "result" in reply, reply
        assert 0 <= reply.get("offset_ms", 0) <= LAST_OFFSET_MS, reply
        if "missing" in reply:
            if kind in STATE_STEPS:
                return None
            raise Stop("not_decided_locally" if kind == "subflow" else "missing_evidence")
        return reply

    def events(self, interp):
        return self.ask("events", interp.now, case=interp.ref, trigger=interp.env["trigger"])["result"]

    def step(self, interp, kind, at, **fields):
        return self.ask(kind, interp.now, case=interp.ref, at=at, **fields)

    def finish(self):
        pass


class Observations:
    """Answers from the case, matching each observation once"""

    def __init__(self, case):
        self.case = case
        self.left = [o for o in case["observations"] if o["kind"] != "event"]

    def events(self, interp):
        return [o for o in self.case["observations"] if o["kind"] == "event"]

    def step(self, interp, kind, at, **fields):
        if kind == "ask":
            kind, fields = "read", {**fields, "op": ASK, "request": {"data": fields["request"]}}
        op = {"signal": fields.get("name"), "subflow": fields.get("name"), "activity": "python"}.get(kind, fields.get("op", kind))
        for o in self.left:
            if not same(o["at"], at) or o["op"] != op:
                continue
            if "request" in o and not same(o["request"], fields.get("request", fields.get("input"))):
                if kind == "subflow":
                    raise Stop("invalid_suite")
                continue
            if kind == "activity" and o["kind"] != "fault":
                continue
            self.left.remove(o)
            status = o["result"]["status"]
            body = {"result": o["result"].get("value")} if status == "ok" and not o["result"].get("by_person") else {"fault": o["result"]}
            who = {"by": o["result"]["by"]} if "by" in o["result"] else {}
            return {**body, **who, "offset_ms": o["offset_ms"]}
        if kind == "activity":
            raise Stop("isolated_runtime_unavailable")
        if kind in STATE_STEPS:
            return None
        if kind == "table_read":
            rows = self.case.get("tables", {})
            return {"result": [{**k, **rows.get(k["table"], {}).get(k["key"], {})} for k in fields["keys"]]}
        raise Stop("not_decided_locally" if kind == "subflow" else "missing_evidence")

    def checks(self, at):
        """How many observations a poll still has"""
        return sum(o["at"]["step_id"] == at["step_id"] and o["at"]["path"] == at["path"] for o in self.left)

    def finish(self):
        if self.left:
            raise Stop("invalid_suite")


class MissingValue(Exception):
    """A step reads a value that is not there: the run ends failed, without a trace of the step"""


class Interp:
    def __init__(self, package, suite_id, case, host, files=None, path=()):
        self.files = files or {}
        self.path = list(path)
        self.m = package["manifest"]
        self.plan = json.loads(base64.b64decode(package["blobs"][self.m["plan"]["sha256"]]))
        self.case = case
        self.suite_id = suite_id
        self.ref = f"{suite_id}/{case['id']}"
        self.host = host
        self.now = self.start = case["clock_ms"]
        self.env = {
            "input": case["inputs"], "config": case["config"], "trigger": {"late_ms": 0, **case.get("trigger", {"kind": "manual"})},
            "run": case.get("run") or {
                "run_id": hashlib.sha256(self.ref.encode()).hexdigest(), "org": "00000000-0000-0000-0000-000000000000",
            },
        }
        self.steps = []
        self.owns = False  # whether a claim got its key
        self.changes = []

    def about(self):
        """What the run is about: the author's line, or else the host of its cause"""
        line, cause = self.plan.get("about", {}).get("subject"), self.case.get("cause", {})
        found = {}
        if line:
            found = {"subject": filled(line, lambda name: pointer(self.env, "/" + name.replace(".", "/"))), "subject_from": "workflow"}
        elif "hostname" in cause:
            found = {"subject": cause["hostname"], "subject_from": "event_host"}
        if "sid" in cause:
            host = {"hostname": cause["hostname"]} if "hostname" in cause else {}
            found["sensor"] = {"sid": cause["sid"], **host, "from": "event"}
        return found

    def value(self, v):
        if "literal" in v:
            return v["literal"]
        if "ref" in v:
            try:
                return pointer(self.env[v["ref"]], v["pointer"])
            except (KeyError, IndexError, TypeError, ValueError):
                raise MissingValue(f"Step `{self.at}`: `{v['pointer']}` of `{v['ref']}` is missing.") from None
        op = v["op"]
        if op == "get":
            source, key, default = v["args"]
            try:
                return self.value(source).get(key["literal"], default["literal"])
            except (KeyError, AttributeError):
                return default["literal"]
        if op in ("and_then", "or_else"):  # the right side is read only when the left one does not decide
            left = self.value(v["args"][0])
            return self.value(v["args"][1]) if left is (op == "and_then") else left
        args = [self.value(a) for a in v["args"]]
        if op == "object":
            return {args[i]: args[i + 1] for i in range(0, len(args), 2)}
        return {"array": lambda: args, "eq": lambda: args[0] == args[1], "ne": lambda: args[0] != args[1],
                "gt": lambda: args[0] > args[1],
                "not": lambda: not args[0], "and": lambda: args[0] and args[1]}[op]()

    def run(self):
        nodes = {n["id"]: n for n in self.plan["nodes"]}
        order = [n["id"] for n in self.plan["nodes"]]
        if not self.path:
            self.events = [{**e, "when": self.start + e["offset_ms"]} for e in self.host.events(self)]
        node_id = self.plan["entry"]
        while node_id:
            n = nodes[node_id]
            if n["use"] == "return":
                return "completed", self.value(n["with"]["value"])
            if n["use"] == "raise":
                return "failed", None
            state, branch = self.attempts(n)
            nxt = n.get("next", {})
            edge = EDGES.get(state, "error" if state == "failed" else None)
            if state == "failed" and self.steps[-1]["reason"] in LOST.get(n["use"], ()) and "timed_out" in nxt:
                edge = self.steps[-1]["state"] = "timed_out"  # a read that nobody answered, once its retries are over
            if edge in nxt:
                last = self.steps[-1]
                branch = last["branch"] = edge
                if nodes[nxt[edge]]["use"] == "caught":
                    self.caught = self.failure(last)
            elif state != "completed":
                return state, None
            following = order[order.index(node_id) + 1 :]
            node_id = nxt.get(branch) if branch else nxt.get("next", following[0] if following else None)
        return "completed", self.value(self.plan["returns"])

    def failure(self, last):
        """What the handler of a failed step reads. The step keeps its state and its reason."""
        code = last["failure"] = last["reason"]
        step, said = last["at"]["step_id"], last["output"] or {}
        detail = {
            "http_refused": f"The destination refused step `{step}`: the service answered with status "
                            f"{said.get('status')}; nothing was done.",
            "not_sent": f"The request of step `{step}` could not be sent; nothing was done.",
        }.get(code, f"The step `{step}` failed: {code}.")
        answer = {"response": said} if code == "http_refused" else {}
        return {"step": step, "reason": code, "status": said.get("status", 0), "detail": detail,
                "attempts": last["at"]["attempt"], **answer}

    def attempts(self, n):
        if "every_s" in n.get("with", {}):
            return self.poll(n)
        attempt = 0
        while True:
            attempt += 1
            at = {"step_id": n["id"], "path": self.path, "attempt": attempt}
            deadline = self.now + n.get("timeout_seconds", 86400) * 1000
            trace = {"at": at, "deadline_ms": deadline}
            w = {k: v for k, v in n.get("with", {}).items()}
            try:
                reply = self.step(n, w, at, trace)
            except (KeyError, IndexError, TypeError):
                reply = {"fault": {"status": "failed", "code": "invalid_value"}}
            when = self.start + reply["offset_ms"] if "offset_ms" in reply else self.now
            if when >= deadline:
                when, reply = deadline, {"fault": {"status": "timed_out", "code": "deadline"}}
            self.now = max(self.now, when)
            fault = reply.get("fault")
            if fault is not None and fault.get("by_person"):
                reply, fault = {**reply, "result": fault.get("value")}, None
            if fault is not None and n["use"] == "effect" and fault["status"] == "timed_out":
                # Nobody knows whether an effect without an answer was carried out.
                fault = {"status": "unknown", "code": "outcome_unknown"}
            state = "completed" if fault is None else STATES[fault["status"]]
            # A refused HTTP call says what the service answered.
            self.env[n["id"]] = trace["output"] = reply.get("result") if fault is None else fault.get("value")
            if fault is not None:
                child = {"timed_out": "child_timeout", "unknown": "child_needs_resolution", "denied": "denied"}.get(
                    fault["status"], "child_outcome")
                if fault.get("code") == "child_outcome":
                    child = "child_outcome"
                denied = fault["status"] == "denied" and n["use"] != "approval"
                trace["reason"] = child if n["use"] == "subflow" else "authorization_revoked" if denied else fault["code"]
            self.steps.append({**trace, "state": state, "clock_ms": self.now})
            retry = n.get("retry", {"max_attempts": 1})
            retried = {"lost": LOST.get(n["use"], ()), "exception": ("user_error",)}
            codes = [c for on in retry.get("on", ["lost"]) for c in retried[on]]
            if self.asks(n):
                codes += ASK_AGAIN
            if fault is None or attempt >= retry["max_attempts"] or fault.get("code") not in codes:
                return state, trace.get("branch")
            self.now += min(60, retry["backoff_s"] * 2 ** (attempt - 1)) * 1000

    def asks(self, n):
        """The question of a step, or None"""
        return self.m["capabilities"].get("asks", {}).get(n["with"]["alias"]["literal"]) if n["use"] == "read" else None

    def poll(self, n):
        """A read that asks again, every_s seconds after an answer, until the condition holds for one"""
        every, deadline = n["with"]["every_s"]["literal"] * 1000, self.now + n["timeout_seconds"] * 1000
        attempt, answered, value = 1, False, None
        while True:
            at = {"step_id": n["id"], "path": self.path, "attempt": attempt}
            before = self.now
            try:
                reply = self.step(n, n["with"], at, {})
            except Stop:
                if attempt == 1 and not getattr(self.host, "checks", lambda at: 0)(at):
                    raise
                reply = {"result": None}  # A suite has no observation of a check that was not ready.
            fault = reply.get("fault")
            self.now = min(deadline, max(before, self.start + reply.get("offset_ms", 0)))
            state, reason = "completed", None
            if fault is None:
                answered, value = True, reply["result"]
                self.at, self.env[n["id"]] = n["id"], value
                try:
                    if value is not None and self.value(n["with"]["until"]):
                        break
                except (MissingValue, TypeError):
                    pass
            elif fault["status"] == "timed_out":
                state, reason = "timed_out", fault["code"]
            elif fault["status"] != "failed" or fault["code"] not in ASKS_AGAIN:
                state, reason, value = STATES[fault["status"]], fault["code"], fault.get("value")
                reason = "authorization_revoked" if state == "blocked" else reason
                break
            if state == "timed_out" or self.now + every >= deadline:
                state, reason = "timed_out", reason or ("not_ready" if answered else "unknown")
                value = None
                break
            self.now += every
            attempt += 1
        self.env[n["id"]] = value
        trace = {"at": at, "deadline_ms": deadline, "output": value, "state": state, "clock_ms": self.now}
        self.steps.append({**trace, "reason": reason} if reason else trace)
        return state, None

    def step(self, n, w, at, trace):
        use = n["use"]
        self.at = n["id"]
        if use == "value":
            return {"result": self.value(w["value"])}
        if use == "branch":
            taken = bool(self.value(w["condition"]))
            trace["branch"] = "then" if taken else "else"
            return {"result": taken}
        if use == "caught":
            return {"result": self.caught}
        if use == "intent":
            return {"result": {k: self.value(v) for k, v in w.items()}}
        if use == "pick":
            arm = "then" if self.value(w["branch"]) else "else"
            return {"result": self.value(w[arm])}
        if use == "sleep":
            return {"result": None, "offset_ms": self.now - self.start + self.value(w["seconds"]) * 1000}
        if use in ("reference", "claim"):
            request = {k: self.value(v) for k, v in w.items()}
            reply = self.host.step(self, use, at, op=use, request=request)
            if reply is not None or use == "reference":
                return reply or {"result": None}
            self.owns = True
            return {"result": {"joined": False, "run_id": self.env["run"]["run_id"]}}
        if use == "collect":
            reply = self.host.step(self, use, at, op=use, request={k: self.value(v) for k, v in w.items()})
            if reply is not None:
                return reply
            limit = w["max_items"]["literal"]
            owns = self.owns or self.env["trigger"].get("key")
            due = [e for e in self.events if e["when"] <= self.now][:limit] if owns else []
            self.events = [e for e in self.events if e not in due]
            return {"result": [e["value"] for e in due]}
        if use == "python":
            args = {}
            for k, v in w.items():
                if v.get("op") == "get" and len(v["args"]) == 2:  # an optional field of a whole value
                    source, key = self.value(v["args"][0]), v["args"][1]["literal"]
                    if key in source:
                        args[k] = source[key]
                else:
                    args[k] = self.value(v)
            return self.host.step(
                self, "activity", at, alias=n["activity"], input=args,
                clock_ms=self.now, budget_ms=n["timeout_seconds"] * 1000, seed=self.case["seed"],
            )
        if use == "read" and self.asks(n):
            return self.host.step(self, "ask", at, alias=w["alias"]["literal"], request=self.value(w["args"])["data"])
        if use == "read":
            if len(json.dumps(self.value(w["args"]))) > INPUT_BYTES:
                return {"fault": {"status": "failed", "code": "input_too_large"}}
            read = self.m["capabilities"]["reads"][w["alias"]["literal"]]
            reply = self.host.step(
                self, "read", at, alias=w["alias"]["literal"], op=read["operation"], request=self.value(w["args"])
            )
            if "result" in reply:
                reply["result"] = projected(reply["result"], read["projection"])
            return reply
        if use in ("effect", "approval"):
            intent = self.value(w["intent"])
            if use == "effect":
                trace["intent"] = intent
            if "reason" in w:
                facts = self.value(w.get("facts", {"literal": {}}))
                text = filled(self.value(w["reason"]), facts.__getitem__, '"')
                trace["approval_reason"] = {"text": text, "parts": [{"text": text}]}
            reply =self.host.step(self, use, at, alias=intent["connection"], op=intent["operation"], request=intent)
            if use == "effect":
                state = "not_applied" if reply.get("fault", {}).get("status") in ("failed", "denied") else "applied"
                self.changes.append({
                    "at": at, "operation": intent["operation"], "connection": intent["connection"], "state": state,
                    "change_id": f"{n['id']}-{at['attempt']}", "run_id": self.env["run"]["run_id"],
                    "workflow": self.m["name"], "sent_ms": self.now,
                    **({k: intent["args"][k] for k in ("extension", "action")} if intent["operation"] == "extension.request@1" else {}),
                })
            if use == "approval" and "result" in reply:
                by = reply.pop("by")
                if reply["result"] is False:
                    said = {"denied_by": by[-1], "approved_by": by[:-1]}
                    return {**reply, "fault": {"status": "denied", "code": "denied", "value": said}}
                return {**reply, "result": {"id": n["id"], "approved_by": by}}
            if named := w.get("projection", {}).get("literal"):
                said = reply.get("fault", reply)
                part = "value" if "fault" in reply else "result"
                if said.get(part):
                    said = {**said, part: answered(said[part], named)}
                    reply = {**reply, "fault": said} if "fault" in reply else said
            return reply
        if use == "subflow":
            alias, inputs = w["child"]["literal"], self.value(w["inputs"])
            try:
                return self.host.step(self, use, at, name=alias, input=inputs)
            except Stop as exc:
                digest = self.m["capabilities"]["children"][alias]
                if str(exc) != "not_decided_locally" or digest + ".bundle.json" not in self.files:
                    raise
            return self.child(n["id"], alias, inputs, digest)
        if use == "signal":
            reply = self.host.step(self, "signal", at, name=w["name"]["literal"])
            if "result" in reply:
                reply["result"] = {"value": reply["result"], "answered_by": reply.pop("by", [None])[0]}
            return reply
        if use == "table_read":
            reply = self.host.step(self, use, at, keys=self.value(w["keys"]))
            if "result" in reply:
                # w.flags reads an absent row as an empty value.
                reply["result"] = [{"value": {}, **r} for r in reply["result"]]
            return reply
        if use == "table_write":
            return self.host.step(self, use, at, ops=self.value(w["ops"]))
        raise ValueError("unsupported node " + use)

    def child(self, step_id, alias, inputs, digest):
        package, config = (json.loads(base64.b64decode(self.files[digest + end])) for end in (".bundle.json", ".config.json"))
        case = {**self.case, "inputs": inputs, "config": config, "trigger": {"kind": "subflow"}}
        run = Interp(package, self.suite_id, case, self.host, self.files, [*self.path, {"scope": step_id, "key": alias}])
        run.now, run.steps, run.events = self.now, self.steps, []
        state, output = run.run()
        self.now = run.now
        if state == "completed":
            return {"result": output}
        if state == "blocked":
            # Only a denial by a person goes up as one.
            by_person = self.steps[-1].get("reason") == "denied"
            return {"fault": {"status": "denied", "code": "denied" if by_person else "child_outcome"}}
        return {"fault": {"status": "failed"}}

    def holds(self, a, report):
        at = [s for s in self.steps if "at" in a and same(s["at"], a["at"])]
        if a["kind"] == "output":
            return same(pointer(report.get("output"), a.get("pointer", "")), a["equals"])
        if a["kind"] == "intent_count":
            return sum("intent" in s for s in self.steps) == a["equals"]
        if a["kind"] == "handled":
            return bool(at) and at[0].get("failure") == a["equals"]
        if a["kind"] == "subject":
            return report["about"].get("subject") == a["equals"]
        if a["kind"] == "approval_reason":
            return bool(at) and at[0].get("approval_reason", {}).get("text") == a["equals"]
        if a["kind"] in ("intent", "branch", "reason"):
            return bool(at) and same(at[0].get(a["kind"]), a["equals"])
        raise ValueError("unsupported assertion " + a["kind"])


def refused(code):
    diagnostic = {"code": code, "severity": "error", "message": "The case was refused."}
    return {"version": 1, "ok": False, "diagnostics": [diagnostic], "reports": []}


def evaluate(req, callback):
    package = req["package"]
    suite = req.get("suite")
    if suite is None:
        suite = json.loads(base64.b64decode(package["blobs"][package["manifest"]["suite"]["sha256"]]))
    suite_id, _, case_id = req["case"].partition("/")
    case = next(c for s in suite["suites"] if s["id"] == suite_id for c in s["cases"] if c["id"] == case_id)
    trigger = case.get("trigger", {})
    if "rule" in trigger and trigger["kind"] != "dr" or "late_ms" in trigger and trigger["kind"] not in ("dr", "schedule"):
        return refused("invalid_suite")
    host = Callbacks() if callback else Observations(case)
    interp = Interp(package, suite_id, case, host, req.get("files"))
    report = {
        "suite_id": suite_id, "case_id": case_id, "steps": interp.steps, "issues": [], "passed": False,
        "about": interp.about(), "changes": interp.changes,
    }
    code = "test_failed"
    try:
        try:
            report["state"], output = interp.run()
        except MissingValue as exc:
            report["state"], report["detail"], output = "failed", str(exc), None
        if output is not None:
            report["output"] = output
        host.finish()
        report["issues"] = [
            "assertion_" + a["kind"] for a in case["expect"]["assertions"] if not interp.holds(a, report)
        ]
        report["passed"] = report["state"] == case["expect"]["state"] and not report["issues"]
    except Stop as exc:
        code = str(exc)
        report.setdefault("state", "not_decided" if code == "not_decided_locally" else "incomplete")
    report["clock_ms"] = interp.now
    diagnostics = [] if report["passed"] else [{"code": code, "severity": "error", "message": "The case failed."}]
    return {"version": 1, "ok": report["passed"], "diagnostics": diagnostics, "reports": [report]}


def main():
    callback = sys.argv[1:] == ["--host", "callback"]
    assert callback or not sys.argv[1:], sys.argv
    req = json.loads(sys.stdin.readline() if callback else sys.stdin.read())
    if req["command"] == "catalog":
        print(CATALOG_RESPONSE)
        return
    response = evaluate(req, callback)
    out({"response": response} if callback else response)
    if not callback and not response["ok"]:
        sys.exit(4)


if __name__ == "__main__":
    main()
