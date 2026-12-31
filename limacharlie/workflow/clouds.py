"""Connections to AWS and Google Cloud, and the reads that a connection declares, checked offline beside the project.

A package names only an alias, so nothing in it says that a connection signs for a
cloud, or which reads it declares. When the ``workflow_connection`` records are YAML files beside the project,
as in a folder of infrastructure as code, this says what the service would refuse:
at the save of the record, at that of the policy, and at the freeze of a release.

The service has more rules, with tables of the hosts and calls of both clouds. What
is not said here can still be refused there. No message repeats a value of a record:
people paste a key into the wrong field.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

from .check import _MAX_RULE_BYTES, _connections, _finding, _rule_files, _table
from .flowcheck import _flow_file, _spans, _Step, _steps
from .reads import HTTP_READS, call_fault, entry_named, not_text

AWS, GOOGLE = "aws", "google_service_account"

_AWS_FIELDS = ("region", "service", "role_arn", "external_id")
_REGION = re.compile(r"[a-z]{2,4}(-[a-z]+)+-[0-9]+")
_SERVICE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ROLE = re.compile(r"arn:aws(-cn|-us-gov)?:iam::[0-9]{12}:role/[A-Za-z0-9_+=,.@/-]+")
_EXTERNAL_ID = re.compile(r"[A-Za-z0-9_+=,.@:/-]{2,1224}")

# The services of AWS whose method and path say what a call does.
_PLAIN = ("s3", "s3express", "s3-object-lambda", "s3-outposts", "execute-api", "lambda")
_ACTION = re.compile(r"[A-Za-z][A-Za-z0-9]{0,127}")
_TARGET = re.compile(r"[A-Za-z0-9_.-]{1,128}\.[A-Za-z][A-Za-z0-9]{0,127}")
_READS = re.compile(r"(Describe|Get|List|Lookup|Search|BatchGet)([A-Z0-9]|$)")

# The service has the same sentences.
_REFUSED = {
    "text": "the action of AWS has to be fixed text, written as AWS writes it: the field Action of query or form, or the "
            "header X-Amz-Target",
    "twice": "the call names the action of AWS more than once; name it in one place: the field Action of query or form, or "
             "the header X-Amz-Target",
    "read": "http.get@1 takes only actions of AWS that read, whose names begin with Describe, Get, List, Lookup, Search or "
            "BatchGet; use http.send@1",
    "send": "the header X-Amz-Target needs http.send@1",
}


def connection_records(paths: Iterable[Path]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """The ``workflow_connection`` records in YAML files of the form of ``sync``: where, name and data"""
    for file in _rule_files(paths):
        if file.stat().st_size > _MAX_RULE_BYTES:
            continue
        raw = file.read_bytes()
        if b"workflow_connection" not in raw:
            continue
        try:
            documents = list(yaml.safe_load_all(raw))
        except (yaml.YAMLError, ValueError, RecursionError):
            continue  # sync refuses the file, and says why.
        for document in documents:
            hives = _table(document, "hives") if isinstance(document, dict) else {}
            for name, record in _table(hives, "workflow_connection").items():
                if isinstance(record, dict) and isinstance(data := record.get("data"), dict):
                    yield f"{file}: {name}", str(name), data


def record_fault(data: Mapping[str, Any]) -> str | None:
    """What the service refuses in a connection to a cloud, or in another one that has a field of these, or None"""
    kind = data.get("kind")
    if kind not in (AWS, GOOGLE):
        found = [f for f in (*_AWS_FIELDS, "subject") if f in data]
        return f"{found[0]} is only for a connection of kind {GOOGLE if found[0] == 'subject' else AWS}" if found else None
    never = ["header", "token_url", "token_params", "client_auth"]
    never += ["scope", "subject", "idempotency_header"] if kind == AWS else _AWS_FIELDS
    for field in never:
        if field in data:
            return f"{field} is not for a connection of kind {kind}"

    def fits(field: str, pattern: re.Pattern[str]) -> bool:
        return isinstance(data[field], str) and pattern.fullmatch(data[field]) is not None

    if kind == GOOGLE:
        scope = data.get("scope")
        return None if isinstance(scope, str) and scope.strip() else "scope must say what the access token may do"
    if "region" not in data or not fits("region", _REGION):
        return "region must be the region that the requests are signed for, such as eu-west-1"
    if "service" not in data or not fits("service", _SERVICE):
        return "service must be the name that AWS signs with, such as ec2"
    if "role_arn" in data and not fits("role_arn", _ROLE):
        return "role_arn must be the ARN of a role, such as arn:aws:iam::123456789012:role/reader"
    if "external_id" in data:
        if "role_arn" not in data:
            return "external_id is only for a connection with a role_arn"
        if not fits("external_id", _EXTERNAL_ID):
            return "external_id must have 2 to 1224 letters, digits or _+=,.@:/-"
    return None


def second_host(data: Mapping[str, Any]) -> str | None:
    """The host that gives a connection its temporary credential, which the policy has to list too"""
    if data["kind"] == GOOGLE:
        return "oauth2.googleapis.com"
    if "role_arn" not in data:
        return None
    region = data["region"]
    end = ".amazonaws.com.cn" if region.startswith("cn-") else ".amazonaws.eu" if region.startswith("eusc-") else ".amazonaws.com"
    return f"sts.{region}{end}"


def _entries(node: ast.expr | None) -> list[tuple[str, ast.expr]]:
    """The fields of a dict that is written in the flow, whose names are literals: the compiler takes no others"""
    if not isinstance(node, ast.Dict):
        return []
    return [(k.value, v) for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and isinstance(k.value, str)]


def _action_fault(args: ast.expr | None, read: bool) -> tuple[str, ast.expr] | None:
    """Why the service refuses the action that a call to AWS names, and where it stands. None when it names none"""
    parts = dict(_entries(args))
    fields = [v for part in ("query", "form") for name, v in _entries(parts.get(part)) if name.lower() in ("action", "operation")]
    target = [v for name, v in _entries(parts.get("headers")) if name.lower().replace("_", "-") == "x-amz-target"]
    if not fields and not target:
        return None
    if len(fields) + len(target) > 1:
        return "twice", (fields + target)[1]
    node = (fields + target)[0]
    text = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""
    if not (_TARGET if target else _ACTION).fullmatch(text):
        return "text", node
    if read and target:
        return "send", node
    if read and not _READS.match(text):
        return "read", node
    return None


def _calls(doc: Mapping[str, Any], steps: Iterable[_Step]) -> Iterator[tuple[_Step, str, str]]:
    """The HTTP steps of a flow, with the alias of the connection and the operation"""
    for step in steps:
        if step.use == "read":
            alias = step.argument("alias", 1)
            found = _table(_table(doc, "reads"), alias.value) if isinstance(alias, ast.Constant) and isinstance(alias.value, str) else {}
            if found.get("operation") in HTTP_READS and isinstance(found.get("binding"), str):
                yield step, found["binding"], found["operation"]
        elif step.use in ("intent", "effect"):  # an effect with a plan has no operation of its own
            operation, connection = step.argument("operation", 1), step.argument("connection")
            if isinstance(operation, ast.Constant) and operation.value == "http.send@1" and isinstance(connection, ast.Constant):
                yield step, str(connection.value), operation.value


def check_clouds(
    doc: Mapping[str, Any],
    files: Mapping[str, bytes],
    paths: Iterable[Path],
    profile: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Say what the service refuses about the HTTP connections that this project uses.

    Args:
        doc: The parsed workflow.toml.
        files: The files of the project.
        paths: Files and folders with ``workflow_connection`` records, as YAML.
        profile: The profile, which names the record of each alias.
        policy: The policy, which can name them too, and has ``http_hosts``.
    """
    names = {**_table(policy or {}, "shared_connections"), **_table(profile or {}, "connections")}
    used = {alias: names[alias] for alias, c in _connections(doc).items() if c.get("adapter") == "http@1" and names.get(alias)}
    if not used:
        return []
    out: list[dict[str, Any]] = []
    records: dict[str, list[dict[str, Any]]] = {}
    for where, name, data in connection_records(paths):
        if name not in used.values():
            continue
        records.setdefault(name, []).append(data)
        if wrong := not_text(data) or record_fault(data):
            out.append(_finding("connection_refused", f"{where}: {wrong}"))
        elif data.get("kind") in (AWS, GOOGLE) and policy is not None:
            host = second_host(data)
            if host and policy.get("http_hosts") and host not in policy["http_hosts"]:
                out.append(_finding(
                    "grant_exceeded",
                    f"policy: http_hosts must include {host}, where the connection {name} gets its temporary credential",
                ))
    # A folder can have the same record for several organizations. Only when each is to AWS do its rules hold.
    aws = {
        alias for alias, name in used.items()
        if name in records and all(r.get("kind") == AWS and r.get("service") not in _PLAIN for r in records[name])
    }
    path = _flow_file(doc)
    for step, alias, operation in _calls(doc, _steps(files, path)):
        args = step.argument("args")
        if operation == "http.query@1":
            # As with AWS: only what holds for the record of each organization.
            faults = [call_fault(data, args) for data in records.get(used.get(alias, ""), ())]
            if not faults or None in faults:
                continue
            why, node = faults[0]
        elif alias in aws and (fault := _action_fault(args, operation == "http.get@1")):
            why, node = _REFUSED[fault[0]], fault[1]
        else:
            continue
        out.append({**_finding("connection_refused", f"step {step.name}: {why}"), "span": _spans(files, path, node)})
    for name, read in _table(doc, "reads").items():
        if not isinstance(read, dict) or read.get("operation") != "http.query@1":
            continue
        known = records.get(used.get(read.get("binding"), ""), [])
        for entry in read.get("entries") or ():
            if known and not any(entry_named(data, entry) for data in known):
                out.append(_finding(
                    "connection_refused",
                    f"workflow.toml: reads.{name}.entries has {entry}, and the connection has no such read; add it to `reads` "
                    "of the record, or use a name that is there",
                ))
    return out
