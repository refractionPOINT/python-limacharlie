"""Connections to AWS and Google whose records lie beside the project. Offline only."""

import json
from pathlib import Path

import pytest
import yaml

from limacharlie.workflow.clouds import _REFUSED, check_clouds, record_fault, second_host

FIXTURES = Path(__file__).parent / "fixtures" / "workflows"
# The records that the service accepts and refuses. It is the service's own file.
RECORDS = json.loads((FIXTURES / "cloud_connections.json").read_text())
AWS = {"kind": "aws", "host": "ec2.eu-west-1.amazonaws.com", "service": "ec2", "region": "eu-west-1", "secret": "hive://secret/k"}
GOOGLE = {"kind": "google_service_account", "host": "compute.googleapis.com", "scope": "s", "secret": "hive://secret/k"}
DOC = {
    "entry": "flow:main",
    "connections": {
        "cloud": {"adapter": "http@1", "operations": ["http.get@1", "http.send@1"]},
        "lc": {"adapter": "lc@1", "operations": ["sensor.get@2"]},
    },
    "reads": {"hosts": {"operation": "http.get@1", "binding": "cloud"}, "sensor": {"operation": "sensor.get@2", "binding": "lc"}},
}
PROFILE = {"connections": {"cloud": "aws-prod"}}


@pytest.mark.parametrize("record", RECORDS["accepted"], ids=lambda r: r["host"])
def test_a_record_that_the_service_takes(record):
    assert record_fault(record) is None


def test_a_record_that_the_service_refuses():
    by_form = [r for r in RECORDS["refused"] if r["why"] == "form"]
    assert len(by_form) > 10
    for record in by_form:
        data = {k: v for k, v in record.items() if k != "why"}
        fault = record_fault(data)
        assert fault, data
        # People paste a key into the wrong field: no sentence repeats a value.
        for field, value in data.items():
            assert field in ("kind", "host") or value.strip() in ("", "a", "x") or value not in fault, fault


@pytest.mark.parametrize("more, host", [
    ({}, None),
    ({"role_arn": "arn:aws:iam::123456789012:role/a"}, "sts.eu-west-1.amazonaws.com"),
    ({"role_arn": "arn:aws-cn:iam::123456789012:role/a", "region": "cn-north-1"}, "sts.cn-north-1.amazonaws.com.cn"),
    ({"role_arn": "arn:aws:iam::123456789012:role/a", "region": "eusc-de-east-1"}, "sts.eusc-de-east-1.amazonaws.eu"),
])
def test_where_a_role_gets_its_keys(more, host):
    assert second_host({**AWS, **more}) == host
    assert second_host(GOOGLE) == "oauth2.googleapis.com"


def check(tmp_path, args, record=AWS, read=False, profile=PROFILE, policy=None, name="aws-prod", form="effect"):
    """What is said about a flow with one call, beside a folder with one record"""
    call = f'w.read("ask", "hosts", args={args})' if read else (
        f'w.{form}("ask", "http.send@1", connection="cloud", target="t", args={args}, operation_key="k")'
    )
    flow = f'async def main(w, event):\n    x = {"await " if read or form == "effect" else ""}{call}\n    return x\n'.encode()
    (tmp_path / "records.yaml").write_text(yaml.safe_dump({"version": 3, "hives": {"workflow_connection": {name: {"data": record}}}}))
    return check_clouds(DOC, {"flow.py": flow}, [tmp_path], profile, policy)


GET = {"method": "GET", "path": "/"}
POST = {"method": "POST", "path": "/"}


@pytest.mark.parametrize("args, read, why", [
    ({"path": "/", "query": {"Action": "DescribeInstances"}}, True, None),
    ({"path": "/", "query": {"Action": "StopInstances"}}, True, "read"),
    # The rule is about words: "Getaway" is not an action that gets.
    ({"path": "/", "query": {"Action": "Listen"}}, True, "read"),
    ({"path": "/", "headers": {"X-Amz-Target": "A_1.ListThings"}}, True, "send"),
    ({**POST, "form": {"Action": "StopInstances", "InstanceId.1": "i-1"}}, False, None),
    ({**POST, "headers": {"x_amz_target": "Service_20110115.StopInstances"}}, False, None),
    ({**POST, "headers": {"X-Amz-Target": "StopInstances"}}, False, "text"),
    ({**POST, "form": {"Action": "Stop Instances"}}, False, "text"),
    ({**POST, "form": {"Action": "StopInstances"}, "query": {"action": "StopInstances"}}, False, "twice"),
    # Whether the path says what the call does, only the service knows.
    ({**POST, "json": {"a": 1}}, False, None),
])
def test_the_action_of_a_call_to_aws(tmp_path, args, read, why):
    found = check(tmp_path, args, read=read)
    assert [(f["code"], f["severity"]) for f in found] == ([("connection_refused", "error")] if why else [])
    if why:
        assert found[0]["message"] == f"step ask: {_REFUSED[why]}" and found[0]["span"]["path"] == "flow.py"
        # The plan of a call that a person approves is judged like the call itself.
        assert read or [f["message"] for f in check(tmp_path, args, form="intent")] == [found[0]["message"]]
        # Nothing of this holds at a service whose method and path say what a call does, or at any other kind.
        assert check(tmp_path, args, {**AWS, "service": "s3"}, read) == []
        assert check(tmp_path, args, GOOGLE, read) == []
        assert check(tmp_path, args, {"kind": "bearer", "host": "a.test", "secret": "hive://secret/k"}, read) == []


def test_an_action_that_the_run_fills_is_refused(tmp_path):
    assert _REFUSED["text"] in check(tmp_path, '{"method": "POST", "path": "/", "form": {"Action": event["what"]}}')[0]["message"]


def test_without_the_record_nothing_is_said(tmp_path):
    wrong = {"path": "/", "query": {"Action": "StopInstances"}}
    assert check(tmp_path, wrong, read=True, name="another") == []
    assert check(tmp_path, wrong, read=True, profile=None) == []
    assert check(tmp_path, wrong, read=True, profile=None, policy={"shared_connections": {"cloud": "aws-prod"}})
    # The same name in two organizations, and only one of them is at AWS.
    folder = tmp_path / "orgs"
    folder.mkdir()
    (folder / "other.yaml").write_text(yaml.safe_dump({"hives": {"workflow_connection": {"aws-prod": {"data": GOOGLE}}}}))
    assert check(tmp_path, wrong, read=True) == []


def test_a_wrong_record_and_the_second_host_are_named(tmp_path):
    fine = {"path": "/", "query": {"Action": "DescribeInstances"}}
    found = check(tmp_path, fine, {**AWS, "region": "AKIAEXAMPLEKEY"}, True)
    assert "records.yaml: aws-prod: region must be" in found[0]["message"] and "AKIA" not in found[0]["message"]
    role = {**AWS, "role_arn": "arn:aws:iam::123456789012:role/reader"}
    policy = {"http_hosts": [AWS["host"]]}
    assert "http_hosts must include sts.eu-west-1.amazonaws.com" in check(tmp_path, fine, role, True, policy=policy)[0]["message"]
    policy["http_hosts"].append("sts.eu-west-1.amazonaws.com")
    assert check(tmp_path, fine, role, True, policy=policy) == []
