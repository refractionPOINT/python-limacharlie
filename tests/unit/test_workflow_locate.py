"""Where addresses are (ip.locate@1): how many one ctx.read takes, and what a fake can answer."""

from types import SimpleNamespace

import pytest

from limacharlie.workflow.generation import newest
from limacharlie.workflow.testing import Fakes, Fault
from limacharlie.workflow.testing.answers import wrong_answer
from limacharlie.workflow.testing.run import _Session, _Stop

FEW = ["country_code", "asn"]


@pytest.fixture
def locate():
    manifest = {
        "activities": {"look": {"reads": ["locations"]}},
        "capabilities": {"reads": {"locations": {
            "adapter": "lc", "operation": "ip.locate@1", "projection": ["/results"], "max_calls": 4,
        }}},
    }
    fakes = Fakes()
    fakes.reads["locations"] = lambda request: {
        "results": [{"country_code": "CA"} for _ in request["ips"]], "data_version": "2026-12",
        "attribution": {"text": "IP Geolocation by DB-IP", "url": "https://db-ip.com"},
    }
    session = _Session(SimpleNamespace(manifest=manifest, children={}, generation=newest()), fakes, fakes.clock_ms)
    message = {"alias": "look", "at": {"step_id": "look", "path": [], "attempt": 1}, "now_ms": fakes.clock_ms}
    return session, lambda args, key="k": session.activity_read(message, "locations", args, key)


@pytest.mark.parametrize("fields, most", [(None, 100), (["ip", "scope", "country_code", "asn"], 560), (FEW, 1000)])
def test_how_many_addresses_a_read_takes_depends_on_its_fields(locate, fields, most):
    session, read = locate
    args = {"fields": fields} if fields else {}
    assert len(read({**args, "ips": ["192.0.2.1"] * most})["results"]) == most
    with pytest.raises(_Stop) as stop:
        read({**args, "ips": ["192.0.2.1"] * (most + 1)}, "more")
    assert stop.value.fault == {"status": "failed", "code": "too_many_addresses"}
    assert f"at most {most} addresses" in session.failures[-1][1]


def test_long_texts_can_be_too_much_for_one_read(locate):
    session, read = locate
    with pytest.raises(_Stop) as stop:
        read({"fields": FEW, "ips": ["x" * 256] * 300})
    assert stop.value.fault == {"status": "failed", "code": "too_many_addresses"}


def test_a_read_without_a_database_ends_the_step(locate):
    session, read = locate
    session.fakes.reads["locations"] = Fault("failed", "ip_data_not_loaded")
    with pytest.raises(_Stop) as stop:
        read({"ips": ["192.0.2.1"]})
    assert stop.value.fault == {"status": "failed", "code": "ip_data_not_loaded"}


@pytest.mark.parametrize("results, wrong", [
    ([{"country_code": "CA"}], "results must have 2 items"),
    ([{"country_code": "CA"}, {"city": "Paris"}], "results[1].city must be left out"),
    ([{"scope": "invalid", "asn": 1}, {}], "results[0] must have nothing but its scope"),
    ([{"scope": "invalid"}, {}], None),
])
def test_a_fake_answers_each_address_with_what_was_asked(results, wrong):
    args = {"ips": ["nothing", "192.0.2.1"], "fields": ["country_code", "asn", "scope"]}
    said = wrong_answer("ip.locate@1", {"results": results}, args)
    assert said is None if wrong is None else wrong in said
