"""Actions of extensions that a workflow calls: what its policy has to list, and what a test may answer. Offline only."""

import pytest

from limacharlie.workflow.check import check_policy, draft_policy
from limacharlie.workflow.flowcheck import extension_actions
from limacharlie.workflow.testing.answers import asks_secret
from limacharlie.workflow.testing.fakes import Fault
from limacharlie.workflow.withheld import withhold

DOC = {
    "name": "desk", "entry": "flow:main", "triggers": ["manual"],
    "connections": {"lc": {"adapter": "lc@1", "operations": ["extension.read@1", "extension.request@1", "sensor.get@2"]}},
    "reads": {
        "queue": {"operation": "extension.read@1", "binding": "lc"},
        "tickets": {"operation": "extension.read@1", "binding": "lc", "extensions": ["ext-desk/find", "ext-desk/list"]},
        "sensor": {"operation": "sensor.get@2", "binding": "lc"},
    },
}
FLOW = b'''from helper import more


async def main(w, event):
    await w.read("a", "queue", args={"extension": "ext-desk", "action": "get_queue", "data": {}})
    await w.poll("p", "queue", args={"extension": "ext-desk", "action": "get_state", "data": {}}, until=lambda a: a)
    await w.read("b", "sensor", args={"extension": "ext-desk", "action": "not_this", "data": {}})
    await w.effect("c", "extension.request@1", connection="lc", target="t", args={"extension": "ext-desk", "action": "create", "data": event})
    plan = w.intent("d", "extension.request@1", connection="lc", target="t", args={"extension": "ext-mdm", "action": "wipe", "data": {}})
    await w.effect("e", plan)
    await w.effect("f", "extension.request@1", connection="lc", target="t", args={"extension": event["x"], "action": "create", "data": {}})
'''
HELPER = b'''async def more(w, event):
    await w.effect("g", "extension.request@1", connection="lc", target="t", args={"extension": "ext-desk", "action": "close", "data": {}})
'''
FILES = {"flow.py": FLOW, "helper.py": HELPER, "broken.py": b"def (", "notes.md": b"ext-desk/none"}
CALLED = ["ext-desk/close", "ext-desk/create", "ext-desk/find", "ext-desk/get_queue", "ext-desk/get_state", "ext-desk/list", "ext-mdm/wipe"]


def test_the_policy_lists_every_action_that_the_package_calls():
    assert extension_actions(DOC, FILES) == CALLED
    policy, todo = draft_policy(DOC, files=FILES)
    assert policy["extensions"] == CALLED and any("ext.request" in line for line in todo)
    policy["identity"] = "hive://secret/bot"
    assert check_policy(DOC, policy, files=FILES) == []
    policy["extensions"] = [x for x in CALLED if x != "ext-mdm/wipe"]
    [found] = check_policy(DOC, policy, files=FILES)
    assert "extensions must include ext-mdm/wipe, which the package calls" in found["message"]


def test_the_words_of_an_extension_that_did_nothing():
    said = {"message": "There is no such ticket"}
    for kind, operation in (("effect", "extension.request@1"), ("read", "extension.read@1")):
        fault = Fault("failed", "extension_refused", response=said)
        assert fault.result(kind, operation) == {"status": "failed", "code": "extension_refused", "value": said}
        assert Fault("failed", "extension_not_found").result(kind, operation) == {"status": "failed", "code": "extension_not_found"}
    with pytest.raises(ValueError, match="response is what the extension says"):
        Fault("failed", "extension_refused", response={"status": 409}).result("effect", "extension.request@1")
    with pytest.raises(ValueError, match="is not a fault of an effect step with http.send@1"):
        Fault("failed", "extension_refused", response=said).result("effect", "http.send@1")
    with pytest.raises(ValueError, match="extension_not_read_only"):
        Fault("failed", "extension_not_read_only").result("effect", "extension.request@1")


def test_a_credential_in_an_answer_is_withheld():
    answer = {"data": {"id": 7, "user": {"api_key": "abcdefgh", "name": "ana"}}}
    assert withhold(answer, ["/data"], []) == (
        {"data": {"id": 7, "user": {"name": "ana"}}, "withheld_fields": ["/data/user/api_key"]}, [])
    named, held = withhold(answer, ["/data/user/api_key"], [])
    assert named == {"data": {"user": {"api_key": "abcdefgh"}}} and held == ["abcdefgh"]
    assert withhold({"omitted": "too_deep"}, ["/data/id"], []) == ({"omitted": "too_deep"}, [])


@pytest.mark.parametrize("data, asks", [
    ({"key": "hive://secret/x"}, True), ({"a": [{"b": " HIVE://Secret/x"}]}, True), ({"a": "see hive://secret/x", "b": 1}, False)])
def test_what_could_pass_for_a_reference_to_a_secret(data, asks):
    assert asks_secret(data) is asks
