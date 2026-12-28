"""D&R rules that start a workflow in another organization are saved with a token of both."""

import base64
import gzip
import json
import time

import pytest
import yaml

from limacharlie.client import Client
from limacharlie.errors import ApiError, AuthenticationError
from limacharlie.sdk._home_orgs import home_orgs, home_token
from limacharlie.sdk.configs import Configs, SyncFailedError
from limacharlie.sdk.hive import Hive, HiveRecord
from limacharlie.sdk.organization import Organization

TENANT = "11111111-1111-4111-8111-111111111111"
HOMES = [f"{n:08x}-2222-4222-8222-222222222222" for n in range(1, 21)]
HOME = HOMES[0]
EVERYTHING = [f"permission.{n}" for n in range(150)] + ["dr.set", "workflow.exec"]


def rule(*orgs):
    return {
        "detect": {"event": "NEW_PROCESS", "op": "exists", "path": "event"},
        "respond": [{"action": "report", "name": "x"}]
        + [{"action": "start workflow", "name": "w", **({"org": org} if org else {})} for org in orgs],
    }


class Service:
    """The token service and the API, with what each was asked"""

    def __init__(self, held):
        self.held = held  # organization -> permissions of the user
        self.mints = []
        self.calls = []
        self.lifetime = 3600
        self.stored = None
        self.refuse_first = False
        self.skipped = []

    def token(self, form):
        self.mints.append(form)
        oids = json.loads(form["oids"]) if "oids" in form else [form["oid"]]
        if any(oid not in self.held for oid in oids):
            raise AuthenticationError("Failed to get JWT: not authorized for the complete organization cohort", code=401)
        asked = form["perms"].split(",") if "perms" in form else None
        claims = {oid: [p for p in self.held[oid] if asked is None or p in asked] for oid in oids}
        payload = json.dumps({"oid": claims, "exp": time.time() + self.lifetime, "n": len(self.mints)}).encode()
        token = f"h.{base64.urlsafe_b64encode(payload).decode().rstrip('=')}.s"
        if len(token) > 12288:
            raise AuthenticationError('Failed to get JWT: {"error_code": "cohort_capacity"}', code=400)
        return token

    def rest(self, url, verb, params=None, is_no_auth=False, extra_headers=None, **_):
        if self.refuse_first:
            self.refuse_first = False
            return 401, {"error": "expired"}
        if verb == "GET":
            return 200, {"data": json.dumps(self.stored), "usr_mtd": {}, "sys_mtd": {}}
        if url.startswith("extension/request/"):
            token = params["impersonator_jwt"]
            request = json.loads(gzip.decompress(base64.b64decode(params["gzdata"])))
            on = {k for k, v in request["options"].items() if v is True}
            hives = {k for k, v in (request["options"]["sync_hives"] or {}).items() if v}
            config = yaml.safe_load(request["config"])
            rules = [r["data"] for h in hives if h.startswith("dr-") for r in config["hives"][h].values()]
            self.calls.append((claims(token), on, hives))
        else:
            token = (extra_headers or {}).get("Authorization", "").removeprefix("Bearer ") if is_no_auth else None
            rules = [json.loads(params["data"])] if params and "data" in params else [self.stored]
            self.calls.append((claims(token) if token else None, url, ()))
        for each in rules:
            for action in each["respond"]:
                home = action.get("org")
                if home and "workflow.exec" not in ((claims(token) if token else {}).get(home) or ()):
                    text = f"starting a workflow in organization {home} requires workflow.exec in that organization too"
                    if url.startswith("extension/request/"):
                        return 400, {"error": "lc_error_code:EXTENSION_ERROR - push refused 1 record(s):\n"
                                              f"dr-general/r add: UNAUTHORIZED: {text}"}
                    return 400, {"error": f"lc_error_code:UNAUTHORIZED - {text}"}
        return 200, {"data": {"skipped": self.skipped, "ops": [{"type": "x", "name": ",".join(sorted(self.calls[-1][2])), "is_added": True}]}}


def claims(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["oid"]


@pytest.fixture
def connect(monkeypatch):
    monkeypatch.setenv("LC_NO_JWT_CACHE", "1")

    def make(held, uid="user", **kwargs):
        service = Service(held)
        monkeypatch.setattr(Client, "_call_jwt_endpoint", lambda self, form, timeout=None: service.token(form))
        monkeypatch.setattr(Client, "_rest_call", lambda self, url, verb, **kw: service.rest(url, verb, **kw))
        if "jwt" not in kwargs:
            kwargs["api_key"] = "key"
        return service, Organization(Client(oid=TENANT, uid=uid, **kwargs))

    return make


def cohorts(service):
    return [json.loads(form["oids"]) for form in service.mints if "oids" in form]


def test_a_rule_for_a_home_organization_is_saved_with_a_token_of_exactly_both(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING, HOMES[1]: EVERYTHING})
    for hive in ("dr-general", "dr-managed", "dr-service"):
        Hive(org, hive).set(HiveRecord("r", rule(HOME)))
        Hive(org, hive).validate(HiveRecord("r", rule(HOME)))
    assert cohorts(service) == [[TENANT, HOME]]  # one token for all of them
    assert [set(call[0]) for call in service.calls] == [{TENANT, HOME}] * 6


@pytest.mark.parametrize("data", [
    rule(), rule(None), rule(TENANT), rule("not an id"), rule(["x"]), {"respond": None}, {"respond": ["x", {}]}, "x", None,
])
def test_other_rules_need_no_home(data):
    assert home_orgs(TENANT, [data]) == ()


def test_the_same_text_in_another_hive_is_not_a_rule(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    with pytest.raises(ApiError):
        Hive(org, "lookup").set(HiveRecord("r", rule(HOME)))
    assert cohorts(service) == []


def test_a_change_of_metadata_only_needs_no_home(connect):
    service, org = connect({TENANT: EVERYTHING})
    service.stored = rule()
    Hive(org, "dr-general").set(HiveRecord("r", enabled=False))
    assert cohorts(service) == []


def test_a_rename_reads_the_rule_to_find_its_home(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    service.stored = rule(HOME)
    Hive(org, "dr-general").rename("r", "s")
    assert set(service.calls[-1][0]) == {TENANT, HOME}


def test_a_token_about_to_expire_is_not_used_again(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    service.lifetime = 60
    for _ in range(2):
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert len(cohorts(service)) == 2


def test_a_token_that_the_api_refused_is_not_used_again(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    service.refuse_first = True
    with pytest.raises(AuthenticationError):
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert len(cohorts(service)) == 2


def test_no_rights_in_the_organization_of_the_rule(connect):
    service, org = connect({HOME: EVERYTHING}, jwt=None, api_key="key")
    token, note = home_token(org.client, TENANT, (HOME,))
    assert token is None and f"You do not have workflow.exec in {TENANT}." in note


def test_the_error_names_the_organization_where_the_right_is_missing(connect):
    held = {TENANT: EVERYTHING, HOMES[0]: EVERYTHING, HOMES[1]: ["dr.set"]}  # HOMES[2]: not a member
    service, org = connect(held)
    with pytest.raises(ApiError) as caught:
        Hive(org, "dr-general").set(HiveRecord("r", rule(*HOMES[:3])))
    assert f"You do not have workflow.exec in {HOMES[2]}, {HOMES[1]}." in caught.value.suggestion
    assert str(caught.value).endswith(caught.value.suggestion)
    assert HOMES[0] not in caught.value.suggestion


def test_a_member_of_no_home_is_refused_by_the_api_and_told_why(connect):
    service, org = connect({TENANT: EVERYTHING})
    with pytest.raises(ApiError) as caught:
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert f"You do not have workflow.exec in {HOME}." in caught.value.suggestion
    assert len(service.calls) == 1


def test_an_organization_key_is_told_that_it_can_never_do_this(connect):
    service, org = connect({TENANT: EVERYTHING}, uid=None)
    with pytest.raises(ApiError) as caught:
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert "Use a user API key" in caught.value.suggestion
    assert cohorts(service) == []


def test_a_given_token_is_never_replaced(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING}, jwt="h.e30.s", api_key="key")
    with pytest.raises(ApiError):
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert service.mints == []


def test_another_error_keeps_its_own_suggestion(connect, monkeypatch):
    service, org = connect({TENANT: EVERYTHING})
    monkeypatch.setattr(service, "rest", lambda *a, **kw: (400, {"error": "bad rule"}))
    with pytest.raises(ApiError) as caught:
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert "workflow.exec" not in str(caught.value)


def test_no_answer_of_the_token_service_is_not_a_missing_right(connect, monkeypatch):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})

    def broken(form):
        error = AuthenticationError("Failed to get JWT: try later", code=503)
        error.unanswered = True
        raise error

    monkeypatch.setattr(service, "token", broken)
    with pytest.raises(AuthenticationError) as caught:
        Hive(org, "dr-general").set(HiveRecord("r", rule(HOME)))
    assert caught.value.unanswered and service.calls == []


def config(*homes):
    return {"version": 3, "outputs": {"o": {"module": "s3"}}, "hives": {
        "dr-general": {f"r{n}": {"data": rule(home)} for n, home in enumerate(homes)},
        "lookup": {"l": {"data": {"lookup_data": {}}}},
    }}


def test_a_push_covers_the_homes_of_all_its_rules(connect):
    service, org = connect({TENANT: ["workflow.exec"], **{home: ["workflow.exec"] for home in HOMES[:15]}})
    homes = HOMES[:15] * 10
    Configs(org).push(config(*homes), sync_outputs=True, sync_hives={"dr-general": True, "lookup": True})
    assert [set(call[0]) for call in service.calls] == [{TENANT}, {TENANT, *HOMES[:15]}]
    assert cohorts(service) == [[TENANT, *HOMES[:15]]]


@pytest.mark.parametrize("how", [{"is_dry_run": True}, {"sync_hives": {"lookup": True}}])
def test_a_push_that_writes_no_such_rule_uses_the_ordinary_token(connect, how):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    how = {"sync_hives": {"dr-general": False, "lookup": True}, **how}
    Configs(org).push(config(HOME), **how)
    assert cohorts(service) == []


def test_no_other_permission_leaves_for_a_home_organization(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    results, errors = Configs(org).push(
        config(HOME), is_force=True, sync_outputs=True, sync_hives={"dr-general": True, "lookup": True})
    rest, rules = service.calls
    assert (set(rest[0]), rest[1], rest[2]) == ({TENANT}, {"is_force", "sync_outputs"}, {"lookup"})
    assert (set(rules[0]), rules[1], rules[2]) == ({TENANT, HOME}, {"is_force"}, {"dr-general"})
    assert set(rules[0][HOME]) == {"dr.set", "workflow.exec"}
    assert ([name for _, _, name in results], errors) == (["lookup", "dr-general"], [])


@pytest.mark.parametrize("skipped, says", [
    ([], "pushed before the D&R rules.\nSuggestion"), (["x"], "pushed before the D&R rules, except: "),
])
def test_refused_rules_say_what_was_pushed_before_them(connect, skipped, says):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING[:-1]})
    service.skipped = [{"hive": "lookup", "key": key, "error": "held back"} for key in skipped]
    with pytest.raises(SyncFailedError) as caught:
        Configs(org).push(config(HOME), sync_outputs=True, sync_hives={"dr-general": True})
    assert says in str(caught.value)
    assert all(key in str(caught.value) for key in skipped)
    assert f"You do not have workflow.exec in {HOME}." in caught.value.suggestion
    assert str(caught.value).count("Suggestion:") == 1


def test_a_refused_rest_says_that_the_rules_were_not_pushed(connect, monkeypatch):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    monkeypatch.setattr(service, "rest", lambda *a, **kw: (400, {"error": "bad output"}))
    with pytest.raises(ApiError, match="The D&R rules were not pushed"):
        Configs(org).push(config(HOME), sync_outputs=True, sync_hives={"dr-general": True})


def test_more_homes_than_one_token_can_cover(connect):
    service, org = connect({TENANT: EVERYTHING, **{home: EVERYTHING for home in HOMES}})
    with pytest.raises(SyncFailedError) as caught:
        Configs(org).push(config(*HOMES[:16]), sync_hives={"dr-general": True})
    assert "16 other organizations" in caught.value.suggestion


def test_a_refused_client_token_does_not_replace_the_one_for_both(connect):
    service, org = connect({TENANT: EVERYTHING, HOME: EVERYTHING})
    service.refuse_first = True
    Configs(org).push(config(HOME), sync_hives={"dr-general": True})
    assert set(service.calls[-1][0]) == {TENANT, HOME}
