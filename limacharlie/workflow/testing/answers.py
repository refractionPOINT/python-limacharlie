"""What an operation answers: ready answers for ``Fakes.ok``, and why the platform could not give another one.

An answer that fits its schema can still be impossible, because it does not
belong to its request: a receipt for another case, or an isolation of another
sensor. The simulator refuses such a fake. :func:`wrong_answer` says which
field it is.
"""

from __future__ import annotations

import inspect
import ipaddress
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from ..contract import CATALOG, canonical, sha256
from ..reads import HTTP_READS

_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:[.,](\d+))?(Z|[+-]\d\d:\d\d)")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_NUMBER = re.compile(r"[1-9][0-9]{0,18}")
_NO_CONTENT = sha256(b"")
_HOUR_MS = 3600 * 1000
_WINDOW_MS = 30 * 24 * _HOUR_MS


def _seconds(text: Any) -> float | None:
    """An RFC 3339 time in epoch seconds, or None"""
    found = _TIME.fullmatch(text) if isinstance(text, str) else None
    if found is None:
        return None
    try:
        at = datetime.fromisoformat(found[1] + found[3].replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.timestamp() + float("0." + (found[2] or "0"))


def _is_uuid(text: Any) -> bool:
    return isinstance(text, str) and _UUID.fullmatch(text) is not None and uuid.UUID(text).int != 0


def _mail_time(text: Any) -> bool:
    """Whether a time is written as Email Security writes it: in UTC, and no zero at the end of a fraction"""
    fraction = text.partition(".")[2] if isinstance(text, str) else ""
    return (_seconds(text) or 0) >= 1 and text.endswith("Z") and "," not in text and not (
        fraction and fraction[-2:] in ("0Z", "Z")
    )


def _same(value: Mapping[str, Any], at: str, want: Any, why: str = "the one of the request") -> str | None:
    """Say that a field is not what it must be, or None. ``at`` is a dotted path"""
    found: Any = value
    for part in at.split("."):
        found = found.get(part) if isinstance(found, Mapping) else None
    if canonical(found) == canonical(want):
        return None
    return f"{at} must be {why}: {want!r}, not {found!r}"


def _first(*reasons: str | None) -> str | None:
    return next((r for r in reasons if r is not None), None)


def _receipt(value: dict[str, Any], *, created: bool) -> str | None:
    receipt = value["receipt"]
    if not _is_uuid(receipt["case_id"]):
        return "receipt.case_id must be a UUID in lower case, and not the zero one"
    if _seconds(receipt["committed_at"]) is None:
        return "receipt.committed_at must be a time such as 2026-01-31T10:00:00Z"
    if receipt["case_number"] < 1:
        return "receipt.case_number must be a number above 0"
    if not created:
        return None
    if value["case_number"] != receipt["case_number"]:
        return "case_number must be the same as receipt.case_number"
    if not value["replayed"] and receipt["outcome"] == "created":
        return None if value["created"] == 1 else "created must be 1 when receipt.outcome is created and replayed is false"
    return None if value["created"] == 0 else "created must be 0 when replayed is true or receipt.outcome is not created"


def _case_create(value, request, args):
    return _receipt(value, created=True)


def _detection(value, request, args):
    event = [k for k in ("detect", "detect_omitted") if k in value]
    if not value["found"] and event:
        return f"{' and '.join(event)} must be left out when found is false"
    return "detect must be left out when detect_omitted is there" if len(event) == 2 else None


def _case_note(value, request, args):
    return _same(value, "receipt.case_number", args["case_number"])


def _look(inner):
    """A look at a receipt that says found: false when there is none"""

    def check(value, request, args):
        if value["found"]:
            if missing := [k for k in ("receipt", "resource_state") if k not in value]:
                return f"{' and '.join(missing)} must be there when found is true"
            return inner(value) if inner else None
        given = [k for k in ("receipt", "resource_state") if k in value]
        return f"{' and '.join(given)} must be left out when found is false" if given else None

    return check


def entity_value(kind: str, value: str) -> str:
    """An entity's value as Cases stores and compares it"""
    return value.lower() if kind in ("ip", "domain", "hash", "email") else value


_STORED = "the one of the request, as a case keeps it"


def _merged_cases(args) -> list[int]:
    return [case["case_number"] for case in args["sources"]]


def _case_merge(value, request, args):
    sources = _merged_cases(args)
    missing = [n for n in sources if n not in value["merged"]]
    return _first(
        _same_case(value, request, args),
        f"merged must be all the sources of the request: {missing} is not there" if missing else None,
        "merged must have only the sources of the request" if len(value["merged"]) != len(sources) else None,
    )


def _case_find(value, request, args):
    seen, most = set(), 0
    for item in value["items"]:
        if item.get("merged") and item["merged_from"]:
            return f"merged_from of case {item['case_number']} must be empty when merged is true"
        for number in (item["case_number"], *item["merged_from"]):
            if number in seen:
                return f"case {number} must be in the answer once: as an item, or in merged_from of one item"
            seen.add(number)
        # The case that is left may have the entity itself, or not.
        most += 1 + len(item["merged_from"])
    if value["more"] and most < 100:
        return f"items must have 100 cases when more is true, with those in merged_from, not {most}"
    return _same(value, "value", entity_value(args["type"], args["value"]), _STORED)


def _case_add_entity(value, request, args):
    if value.get("changed", True) and value.get("verdict") != args.get("verdict"):
        return "verdict must be the one of the request, unless changed is false"
    return _first(
        _same_case(value, request, args),
        _same(value, "type", args["type"]),
        _same(value, "value", entity_value(args["type"], args["value"]), _STORED),
    )


def _case_list(value, request, args):
    if len(value["items"]) > args.get("limit", 100):
        return f"items must have at most the limit of the request: {args.get('limit', 100)}, not {len(value['items'])}"
    for item in value["items"]:
        if not args["created_from_ms"] <= item["created_ms"] < args["created_until_ms"]:
            return f"created_ms of case {item['case_number']} must be in the time range of the request"
    return None


def _same_case(value, request, args):
    return _same(value, "case_number", args["case_number"])


def _case_get(value, request, args):
    if wrong := _same_case(value, request, args):
        return wrong
    if value["found"]:
        missing = [k for k in ("status", "severity", "last_updated_at") if not value.get(k)]
        return f"{' and '.join(missing)} must be there when found is true" if missing else None
    given = [
        k for k in ("status", "severity", "last_updated_at", "assignees", "summary", "detections_count", "merged")
        if value.get(k)
    ]
    return f"{' and '.join(given)} must be empty when found is false" if given else None


def _http(operation):
    def check(value, request, args):
        status = value["status"]
        bodies = [k for k in ("json", "text", "omitted") if k in value]
        if len(bodies) > 1:
            return f"{' and '.join(bodies)} must not be there together: an answer has one of json, text and omitted"
        if 200 <= status < 300 or operation in HTTP_READS and status == 404:
            return None
        fault = "http_refused" if 400 <= status < 500 and status not in (408, 429) else "unknown"
        said = ' and response={"status": %d}' % status if fault == "unknown" and operation in HTTP_READS else ""
        return f"status must be one of a success; give another answer as a failure with the code {fault}{said}"

    return check


def _extension(value, request, args):
    if "data" in value and "omitted" in value:
        return "data and omitted must not be there together: omitted says why there is no data"
    levels = CATALOG["operations"]["extension.request@1"]["limits"]["levels"]
    if deeper(value.get("data"), levels):
        return f'data has more than {levels} levels, so the platform answers {{"omitted": "too_deep"}}'
    return None


def deeper(value: Any, levels: int) -> bool:
    """Whether objects and lists are in each other more than ``levels`` times"""
    row = [value]
    for _ in range(levels):
        row = [y for x in row if isinstance(x, (dict, list)) for y in (x.values() if isinstance(x, dict) else x)]
    return any(isinstance(x, (dict, list)) for x in row)


def asks_secret(value: Any) -> bool:
    """Whether a text in the value is a reference to a secret, or could pass for one"""
    if isinstance(value, dict):
        return any(map(asks_secret, value.values()))
    if isinstance(value, list):
        return any(map(asks_secret, value))
    return isinstance(value, str) and value.strip().lower().startswith("hive://secret/")


def _search_page(value, request, args):
    rows, limit, missing = value["rows"], args.get("limit", 10), value["missing"]
    if value["count"] != len(rows):
        return f"count must be the number of rows: {len(rows)}, not {value['count']}"
    if len(rows) > limit:
        return f"rows must have at most the limit of the request: {limit}, not {len(rows)}"
    if (size := sum(len(canonical(row)) for row in rows)) > 48 << 10:
        return f"rows must have at most {48 << 10} bytes of JSON, not {size}: the next page has the rest"
    if value["stopped"] in ("end", "cut"):
        if value["cursor"]:
            return f"cursor must be empty when stopped is {value['stopped']!r}"
    elif not value["cursor"]:
        return f"cursor must be there when stopped is {value['stopped']!r}"
    if bool(missing["other"]) != bool(missing["other_reasons"]):
        return "missing must have other_reasons when other is not 0, and none when it is 0"
    if missing["other_reasons"] != sorted(missing["other_reasons"]):
        return "other_reasons of missing must be sorted"
    return None


def _same_sensor(value, request, args):
    return _same(value, "sid", args["sid"])


def _sensor_get(value, request, args):
    if wrong := _same_sensor(value, request, args):
        return wrong
    given = [k for k in ("hostname", "tags") if value.get(k)]
    if not value["found"] and given:
        return f"{' and '.join(given)} must be empty when found is false"
    return None


def _isolation(requested):
    def check(value, request, args):
        return _first(
            _same_sensor(value, request, args),
            _same(value, "requested", requested, "what this operation asks for"),
        )

    return check


def _stored(tags):
    return list(dict.fromkeys(t.strip().lower() for t in tags))


def _sensor_tag(value, request, args):
    if wrong := _same_sensor(value, request, args):
        return wrong
    tags = value["tags"]
    for tag in tags:
        if tag != tag.strip().lower():
            return f"tags must be in lower case, as a sensor keeps them: {tag.strip().lower()!r}, not {tag!r}"
    if not value["tags_complete"]:
        return None
    for tag in _stored(args.get("add", [])):
        if tag not in tags:
            return f"tags must have {tag!r}, which the request adds: they are the tags after the change"
    for tag in _stored(args.get("remove", [])):
        if tag in tags:
            return f"tags must not have {tag!r}, which the request removes: they are the tags after the change"
    return None


def _sensor_count(value, request, args):
    limit = args.get("at_most", 1000)
    if value["count"] > limit:
        return f"count must be at most the at_most of the request: {limit}, not {value['count']}"
    if value["more"] and value["count"] != limit:
        return f"count must be the at_most of the request when more is true: {limit}, not {value['count']}"
    return None


def _adapter(enabled):
    def check(value, request, args):
        return _first(
            _same(value, "name", args["name"]),
            _same(value, "enabled", enabled, "what this operation does"),
        )

    return check


def _same_adapter(value, request, args):
    return _same(value, "name", args["name"])


def _adapter_get(value, request, args):
    if wrong := _same_adapter(value, request, args):
        return wrong
    has = {k: k in value for k in ("enabled", "version")}
    if value["found"]:
        missing = [k for k in has if not has[k]]
        return f"{' and '.join(missing)} must be there when found is true" if missing else None
    given = [k for k in has if has[k]]
    return f"{' and '.join(given)} must be left out when found is false" if given else None


def _event_around(value, request, args):
    if not value["found"]:
        if not value.get("reason"):
            return "reason must be there when found is false"
        given = [k for k in ("sid", "detected_ms", "rows") if value.get(k)]
        return f"{' and '.join(given)} must be left out or empty when found is false" if given else None
    if missing := [k for k in ("sid", "detected_ms") if not value.get(k)]:
        return f"{' and '.join(missing)} must be there when found is true"
    if value.get("reason"):
        return "reason must be left out when found is true"
    order = ("start_ms", "complete_from_ms", "detected_ms", "complete_until_ms", "end_ms")
    for a, b in zip(order, order[1:]):
        if value[a] > value[b]:
            return f"{a} must not be after {b}"
    limit = args.get("limit", 100)
    if len(value["rows"]) > limit:
        return f"rows must have at most the limit of the request: {limit}, not {len(value['rows'])}"
    return None


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip())
    except ValueError:
        return False
    return True


def wrong_time(operation: str, args: Mapping[str, Any], now_ms: int) -> str | None:
    """Say which time the index of people and machines cannot answer for, or None.

    The step fails with ``invalid_request`` then. Whether a value can be an
    identifier of its type is not checked here: the simulator knows that, for
    the steps of a flow.
    """
    if operation == "entity.resolve@2" and "at_ms" in args:
        if args.get("type", "ip") != "ip" or not _is_address(args["value"]):
            return "at_ms asks who had an IP address at that time, and this asks for no IP address"
    if operation == "entity.activity@1" and "since_ms" in args:
        since, until = args["since_ms"], args.get("until_ms")
        if until is None:
            # The hour is for a flow that takes 30 days off the time at which its run began.
            if now_ms - since > _WINDOW_MS + _HOUR_MS:
                return "since_ms is more than 30 days ago: give until_ms too, at most 30 days after it"
        elif until < since:
            return "until_ms must not be before since_ms"
        elif until - since > _WINDOW_MS:
            return "until_ms must be at most 30 days after since_ms"
    return None


def _is_kind(entity_id: Any, kind: Any) -> bool:
    return str(entity_id).startswith({"user": "eu_", "host": "eh_"}.get(kind, "?"))


def _resolved(value, request, args):
    confirmed, possible, candidates = value["confirmed_count"], value["possible_count"], value["candidates"]
    if confirmed:
        want = "matched" if confirmed == 1 else "ambiguous"
    elif possible:
        want = "possible"
    else:
        want = "not_ready" if value["outcome"] == "not_ready" else "none"
    why = f"what follows from confirmed_count {confirmed} and possible_count {possible}"
    if wrong := _same(value, "outcome", want, why):
        return wrong
    if len(candidates) != min(20, confirmed + possible):
        return f"candidates must have {min(20, confirmed + possible)} items: {why}, at most 20"
    for i, one in enumerate(candidates):
        if not _is_kind(one["entity_id"], one["kind"]):
            return f"candidates[{i}].entity_id must begin with eu_ for a user and with eh_ for a host"
        if (one["confidence"] != "possible") != (i < confirmed):
            return f"candidates[{i}].confidence must be {'authoritative or corroborated' if i < confirmed else 'possible'}: {why}"
    of_one = ("entity_id", "kind", "confidence", "approximate")
    if want != "matched":
        given = [k for k in of_one if k in value]
        return f"{' and '.join(given)} must be left out when outcome is {want}" if given else None
    return _first(*(_same(value, k, candidates[0][k], "the one of the first candidate") for k in of_one))


def _same_entity(value, args):
    if (value.get("entity_id") != args["entity_id"]) == value.get("merged", False):
        return None
    return (
        f"entity_id must be the one of the request: {args['entity_id']!r}. Only one that was merged into another has "
        "the ID of that one, and merged true"
    )


def _card(value, request, args):
    if value["outcome"] != "found":
        may = {"outcome", "logons_status", "hidden_by_scope", "observed_at_ms", "freshness"}
        given = [k for k in sorted(value) if k not in may and (k != "merged" or value[k])]
        return f"{' and '.join(given)} must be left out when outcome is {value['outcome']}" if given else None
    needed = ("entity_id", "kind", "emails", "sensor_ids", "identifiers", "related", "cloud")
    if missing := [k for k in needed if k not in value]:
        return f"{' and '.join(missing)} must be there when outcome is found"
    if not _is_kind(value["entity_id"], value["kind"]):
        return "entity_id must begin with eu_ for a user and with eh_ for a host"
    if ("logons" in value) == (value["logons_status"] == "no_permission"):
        return "logons must be left out when logons_status is no_permission, and be there otherwise"
    if "account" in value and value["kind"] != "user":
        return "account must be left out when kind is host"
    if "left_out" in value and not any(value["left_out"].values()):
        return "left_out must be left out when it counts nothing"
    return _same_entity(value, args)


_SOURCES = ("email", "detections", "sensors", "findings")
_BY_SENSOR = ("detections", "sensors")


def _activity_source(name: str, source: Mapping[str, Any], logons: str) -> str | None:
    status, items, more = source["status"], source.get("items"), source["more"]
    if status == "partial":
        return None if items and more else f"{name} must have items and more true when its status is partial"
    if status == "ok":
        if items is None:
            return f"{name}.items must be there when its status is ok, also when it is empty"
        return f"{name}.more must be false when there are no items" if more and not items else None
    if items is not None or more:
        return f"{name} must have no items and more false when its status is {status}"
    if status == "nothing_to_search" and name in _BY_SENSOR and logons != "ok":
        # There may be sensors that only the logons know.
        return f"{name}.status must not be nothing_to_search when logons_status is {logons}"
    return None


def _activity(value, request, args):
    # The answer comes after the check of the request, so a minute more is right.
    if "until_ms" not in args and wrong_time("entity.activity@1", args, value["observed_at_ms"] - 60 * 1000):
        return "observed_at_ms must be at most 30 days after the since_ms of the request, which has no until_ms"
    there = [name for name in _SOURCES if name in value]
    if value["outcome"] != "found":
        given = there + [k for k in ("entity_id", "since_ms", "until_ms") if k in value]
        given += [k for k in ("merged", "complete") if value.get(k)]
        return f"{' and '.join(given)} must be left out or false when outcome is {value['outcome']}" if given else None
    if missing := [k for k in ("entity_id", "since_ms", "until_ms") if k not in value]:
        return f"{' and '.join(missing)} must be there when outcome is found"
    if value["since_ms"] > value["until_ms"]:
        return "since_ms must not be after until_ms"
    asked = [name for name in _SOURCES if name in args.get("sources", _SOURCES)]
    if missing := [name for name in asked if name not in there]:
        return f"{' and '.join(missing)} must be there: the request asks for it"
    if other := [name for name in there if name not in asked]:
        return f"{' and '.join(other)} must be left out: the request does not ask for it"
    if wrong := _first(
        _same_entity(value, args), *(_activity_source(name, value[name], value["logons_status"]) for name in there)
    ):
        return wrong
    whole = not value.get("hidden_by_scope", False) and all(
        not value[name]["more"] and value[name]["status"] in ("ok", "nothing_to_search")
        and (name not in _BY_SENSOR or value["logons_status"] == "ok")
        for name in there
    )
    return _same(value, "complete", whole, "what follows from the sources, logons_status and hidden_by_scope")


def _same_mail(value, request, args):
    return _same(value, "msg_uuid", args["msg_uuid"])


def _mail_message(value, request, args):
    if wrong := _same_mail(value, request, args):
        return wrong
    if value.get("found") is False:
        given = [
            k for k in (
                "provider", "mailbox_id", "updated_at", "verdict", "sender", "sender_domain", "subject", "subject_cut",
            )
            if value.get(k)
        ]
        return f"{' and '.join(given)} must be left out when found is false" if given else None
    if not str(value.get("mailbox_id", "")).strip():
        return "mailbox_id must not be empty"
    if missing := [k for k in ("provider", "verdict") if not value.get(k)]:
        return f"{' and '.join(missing)} must be there when found is true"
    if not _mail_time(value.get("updated_at")):
        return "updated_at must be a time in UTC such as 2026-01-31T10:00:00Z, with no zero at the end of a fraction"
    if value.get("subject_cut") and len(value.get("subject", "")) != 500:
        return f"subject must have 500 characters when subject_cut is true, not {len(value.get('subject', ''))}"
    return None


def _wrong_copies(copies):
    """Say what is wrong in a list of copies of an email, or None"""
    seen = set()
    for m in copies:
        if m["msg_uuid"] in seen:
            return f"items must have the copy {m['msg_uuid']} once"
        seen.add(m["msg_uuid"])
        if not m["mailbox_id"].strip():
            return "mailbox_id of a copy must not be empty"
        if not _mail_time(m["updated_at"]):
            return (
                "updated_at of a copy must be a time in UTC such as 2026-01-31T10:00:00Z, with no zero at the end of "
                "a fraction"
            )
    return None


def _mail_copies(value, request, args):
    if not value["found"]:
        given = [k for k in ("group_id", "items", "total", "more") if value.get(k)]
        return f"{' and '.join(given)} must be left out or empty when found is false" if given else None
    if wrong := _wrong_copies(value["items"]):
        return wrong
    if value["total"] < len(value["items"]) or value["more"] != (value["total"] > len(value["items"])):
        return "total must be the number of items, and more than that exactly when more is true"
    if not value.get("group_id") and value["total"] != 1:
        return "group_id must be there when the email has more than one copy"
    if all(m["msg_uuid"] != args["msg_uuid"] for m in value["items"]):
        return f"items must have the email of the request: {args['msg_uuid']!r}"
    return None


def _mail_copies_action(value, request, args):
    if wrong := _same(value, "bulk_id", args["bulk_id"]):
        return wrong
    given = [k for k in ("state", "counts", "items") if value.get(k)]
    if not value["found"]:
        return f"{' and '.join(given)} must be left out or empty when found is false" if given else None
    if missing := [k for k in ("state", "counts") if k not in value]:
        return f"{' and '.join(missing)} must be there when found is true"
    return _same(value, "counts", count_copies(value["items"]), "how many items have each result")


def count_copies(items) -> dict[str, int]:
    """The ``counts`` of ``mail.copies_action@1`` for its items"""
    results = [i["result"] for i in items]
    names = ("pending", "ok", "skipped", "changed", "failed", "alert_only", "not_found")
    return {"total": len(results), **{n: results.count(n) for n in names}}


def _mail_copies_quarantine(value, request, args):
    return _same(value, "accepted", True, "true, or give a Fault")


def _mail_action(value, request, args):
    asked = args["request"]
    if wrong := _first(
        _same(value, "msg_uuid", asked["msg_uuid"]),
        _same(value, "action_id", args["action_id"]) if args.get("action_id") else None,
    ):
        return wrong
    placement, result = value["placement"], value["result"]
    if placement == "unconfirmed":
        return "completed_at must be empty when placement is unconfirmed" if value.get("completed_at") else None
    if asked["provider"] != "m365":
        return f"placement must be unconfirmed for the provider {asked['provider']}"
    if not _mail_time(value.get("completed_at")):
        return "completed_at must be a time in UTC such as 2026-01-31T10:00:00Z, with no zero at the end of a fraction"
    if (_seconds(value["completed_at"]) or 0) < (_seconds(asked["expected_updated_at"]) or 0):
        return "completed_at must not be before the expected_updated_at of the request"
    want = {"quarantine_observed": ("ok",), "already_quarantined": ("skipped",), "fallback": ("ok", "skipped", "failed")}
    if result not in want.get(placement, ()):
        return f"result must be {' or '.join(want.get(placement, ()))} when placement is {placement}"
    return None


def _okta_user(value, request, args):
    if wrong := _same(value, "user_id", args["user_id"]):
        return wrong
    if (_seconds(value["revision"]) or 0) < 1:
        return "revision must be a time in UTC such as 2026-01-31T10:00:00Z"
    return None


def _okta_suspend(value, request, args):
    return _first(
        *(_same(value, k, args[k]) for k in ("user_id", "principal_id", "org_id")),
        _same(value, "revision", args["expected_revision"], "the expected_revision of the request"),
        _same(value, "acknowledged", True, "true, or give a Fault"),
    )


def _quota_plan(value, request, args):
    need = value["usage"] + args["headroom"]
    base = max(value["quota"], value["last_requested"])
    following = base + args["increment"]
    desired = 0
    if value["pending"]:
        decision = "pending"
    elif value["quota"] < value["last_requested"]:
        decision = "drift"
    elif need <= base:
        decision = "sufficient"
    elif value["observed_at_ms"] < value.get("cooldown_until_ms", 0):
        decision = "cooldown"
    elif following > args["ceiling"] or following < need:
        decision = "limit"
    else:
        decision, desired = "raise", following
    why = "what follows from the usage, the quota and the request"
    return _first(_same(value, "decision", decision, why), _same(value, "desired", desired, why))


def _quota_raise(value, request, args):
    return _same(value, "requested", args["desired"], "the desired quota of the request")


def _ticket_plan(value, request, args):
    from_cases = args["origin"] == "cases"
    if args["field"] == "comment":
        peer = value["peer_id"]
        if peer and not (_NUMBER.fullmatch(peer) if from_cases else _is_uuid(peer)):
            return f"peer_id must be {'the number of a Jira comment' if from_cases else 'the UUID of a note'}, or empty"
        if value["decision"] == "send" and value["content_sha256"] == _NO_CONTENT:
            return "content_sha256 must not be that of an empty text when decision is send"
        return None
    if wrong := _first(
        _same(value, "peer_id", "", "empty, as only a comment has one"),
        _same(value, "content_sha256", _NO_CONTENT, "the hash of an empty text, as only a comment has one"),
    ):
        return wrong
    if value["decision"] != "send":
        return None
    kept, moved = ("case_status", "jira_status") if from_cases else ("jira_status", "case_status")
    if value[moved] == args.get(moved):
        return f"{moved} must not be the one of the request when decision is send: then nothing is left to change"
    return _same(value, kept, args.get(kept))


def _ticket_sync(value, request, args):
    link, plan = args["link"], args["plan"]
    from_cases = link["origin"] == "cases"
    kept, moved = ("case_revision", "jira_revision") if from_cases else ("jira_revision", "case_revision")
    if wrong := _first(
        _same(value, "content_sha256", plan["content_sha256"], "the one of the plan"),
        _same(value, "cursor", str(int(plan["cursor"]) + 1), "the cursor of the plan and one more"),
        _same(value, "field", link["field"], "the one of the link"),
        _same(value, "origin", link["origin"], "the one of the link"),
        _same(value, kept, plan[kept], "the one of the plan, as the change comes from that side"),
    ):
        return wrong
    if value[moved] == plan[moved]:
        return f"{moved} must not be the one of the plan: the change gives it a new one"
    if link["field"] == "status":
        return _first(*(_same(value, k, "", "empty, as only a comment has one") for k in ("note_id", "comment_id")))
    if not _is_uuid(value["note_id"]):
        return "note_id must be the UUID of a note"
    if not _NUMBER.fullmatch(value["comment_id"]):
        return "comment_id must be the number of a Jira comment"
    source, peer = ("note_id", "comment_id") if from_cases else ("comment_id", "note_id")
    return _first(
        _same(value, source, link["source_id"], "the source_id of the link"),
        _same(value, peer, plan["peer_id"], "the peer_id of the plan") if plan["peer_id"] else None,
    )


def too_many_addresses(limits: Mapping[str, int], args: Mapping[str, Any]) -> str | None:
    """Say that a read of ip.locate@1 asks for more addresses than one takes, or None.

    ``limits`` is that of the operation in the catalog. How many a read takes
    depends only on its fields, so a test with this many says what a run does.
    """
    sizes = {name.removesuffix("_bytes"): size for name, size in limits.items() if name.endswith("_bytes")}
    whole, answer = sizes.pop("request"), sizes.pop("results")
    most = min(answer // sum(sizes[f] for f in args.get("fields") or sizes) // 10 * 10, limits["addresses"])
    if len(args["ips"]) <= most and len(canonical(args)) <= whole:
        return None
    return (
        f"one read takes at most {most} addresses with these fields, in {whole >> 10} KiB of arguments. "
        "Ask for the rest in another read, or for fewer fields"
    )


def _locations(value, request, args):
    results, fields = value["results"], args.get("fields")
    if len(results) != len(args["ips"]):
        return f"results must have {len(args['ips'])} items, one for each address of the request and in its order"
    for i, found in enumerate(results):
        if fields and (other := sorted(set(found) - set(fields))):
            return f"results[{i}].{other[0]} must be left out: the request does not name it in fields"
        if found.get("scope") == "invalid" and len(found) > 1:
            return f"results[{i}] must have nothing but its scope, as invalid means that the text is no address"
    return None


_CHECKS: dict[str, Callable[..., str | None]] = {
    "adapter.disable@3": _adapter(False),
    "adapter.enable@3": _adapter(True),
    "adapter.get@1": _adapter_get,
    "adapter.restart@1": _same_adapter,
    "cases.add_entity@1": _case_add_entity,
    "cases.create@2": _case_create,
    "cases.find_by_entity@1": _case_find,
    "cases.get@1": _case_get,
    "cases.link@1": _same_case,
    "cases.list@1": _case_list,
    "cases.merge@2": _case_merge,
    "cases.note@2": _case_note,
    "cases.note_receipt@2": _look(None),
    "cases.receipt@2": _look(lambda value: _receipt(value, created=False)),
    "cases.update@2": _same_case,
    "detection.get@1": _detection,
    "entity.activity@1": _activity,
    "entity.get@1": _card,
    "entity.resolve@2": _resolved,
    "event.around@2": _event_around,
    "extension.read@1": _extension,
    "extension.request@1": _extension,
    "http.get@1": _http("http.get@1"),
    "http.query@1": _http("http.query@1"),
    "http.send@1": _http("http.send@1"),
    "ip.locate@1": _locations,
    "jira.inspect@1": _ticket_plan,
    "jira.sync@1": _ticket_sync,
    "mail.action@1": _mail_action,
    "mail.copies@1": _mail_copies,
    "mail.copies_action@1": _mail_copies_action,
    "mail.message@2": _mail_message,
    "mail.message@3": _mail_message,
    "mail.quarantine@2": _same_mail,
    "mail.quarantine_copies@2": _mail_copies_quarantine,
    "okta.suspend@1": _okta_suspend,
    "okta.user@1": _okta_user,
    "quota.sensor_plan@1": _quota_plan,
    "quota.sensor_raise@1": _quota_raise,
    "search.query@2": _search_page,
    "sensor.count@1": _sensor_count,
    "sensor.get@2": _sensor_get,
    "sensor.isolate@1": _isolation(True),
    "sensor.rejoin@1": _isolation(False),
    "sensor.tag@1": _sensor_tag,
}


def wrong_answer(operation: str, value: Any, request: Mapping[str, Any]) -> str | None:
    """Say which field of an answer cannot belong to its request, and what is expected, or None.

    ``value`` fits the operation's ``outputs`` and ``request`` its ``inputs``
    (or is the intent of an effect). None is no proof: the simulator decides.
    """
    check = _CHECKS.get(operation)
    if check is None:
        return None
    args = request.get("args")
    try:
        return check(value, request, args if isinstance(args, Mapping) else request)
    except (KeyError, TypeError, AttributeError, ValueError):
        return None  # A request that the simulator refuses too, with its own reason.


# ---- Ready answers ----


class _Ready:
    """What the ready answers of one Fakes remember: the numbers of its cases"""

    def __init__(self) -> None:
        self.numbers: dict[bytes, int] = {}

    def number(self, intent: Mapping[str, Any]) -> int:
        """A case number for each new case, and the same one for the same request"""
        return self.numbers.setdefault(canonical(intent), len(self.numbers) + 1)


def _id(intent: Mapping[str, Any], what: str) -> str:
    return sha256(canonical([what, intent]))


def _uuid(intent: Mapping[str, Any], what: str) -> str:
    return str(uuid.UUID(_id(intent, what)[:32], version=4))


def _rfc3339(now_ms: int) -> str:
    at = datetime.fromtimestamp(now_ms // 1000, timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S") + (f".{now_ms % 1000:03d}" if now_ms % 1000 else "") + "Z"


def _ok_case_create(intent, now_ms, state, *, case_number=None, case_id=None, outcome="created"):
    number = state.number(intent) if case_number is None else case_number
    return {
        "created": int(outcome == "created"),
        "case_number": number,
        "replayed": False,
        "resource_state": "present",
        "receipt": {
            "version": 1,
            "operation_id": _id(intent, "operation"),
            "request_sha256": sha256(canonical(intent)),
            "case_id": case_id or str(uuid.UUID(sha256(f"case {number}".encode())[:32], version=4)),
            "case_number": number,
            "outcome": outcome,
            "committed_at": _rfc3339(now_ms),
        },
    }


def _ok_case_note(intent, now_ms, state, *, event_id=None):
    number = intent["args"]["case_number"]
    return {
        "receipt": {
            "version": 1,
            "operation_id": _id(intent, "operation"),
            "request_sha256": sha256(canonical(intent)),
            "case_id": str(uuid.UUID(sha256(f"case {number}".encode())[:32], version=4)),
            "case_number": number,
            "event_id": event_id or _uuid(intent, "event"),
            "outcome": "created",
            "committed_at": _rfc3339(now_ms),
        },
        "resource_state": "present",
        "replayed": False,
    }


def _ok_case_update(intent, now_ms, state, *, last_updated_at=None, changed=True):
    return {
        "case_number": intent["args"]["case_number"],
        "last_updated_at": last_updated_at or _rfc3339(now_ms),
        "changed": changed,
    }


def _ok_case_link(intent, now_ms, state, *, changed=True):
    return {"case_number": intent["args"]["case_number"], "linked": True, "changed": changed}


def _made(changed):
    # Without an answer to its request, the service finds the result but not who made it.
    return {} if changed is None else {"changed": changed}


def _ok_case_merge(intent, now_ms, state, *, last_updated_at=None, changed=True):
    args = intent["args"]
    return {
        "case_number": args["case_number"],
        "merged": _merged_cases(args),
        **_made(changed),
        "last_updated_at": last_updated_at or _rfc3339(now_ms),
    }


def _ok_case_add_entity(intent, now_ms, state, *, changed=True, verdict=None):
    args = intent["args"]
    said = verdict if changed is False and verdict is not None else args.get("verdict")
    return {
        "case_number": args["case_number"],
        "type": args["type"],
        "value": entity_value(args["type"], args["value"]),
        **_made(changed),
        **({"verdict": said} if said else {}),
    }


_NOTHING = object()


def _ok_http_send(intent, now_ms, state, *, status=200, json=_NOTHING, text=_NOTHING):
    return {"status": status, **({} if json is _NOTHING else {"json": json}), **({} if text is _NOTHING else {"text": text})}


def _ok_extension(intent, now_ms, state, *, data=_NOTHING):
    return {"data": {} if data is _NOTHING else data}


def _ok_isolation(requested):
    def ready(intent, now_ms, state, *, isolated=requested, changed=True):
        return {"sid": intent["args"]["sid"], "requested": requested, "isolated": isolated, "changed": changed}

    return ready


def _ok_sensor_tag(intent, now_ms, state, *, tags=()):
    args = intent["args"]
    removed = _stored(args.get("remove", []))
    return {
        "sid": args["sid"],
        "tags": [t for t in _stored([*tags, *args.get("add", [])]) if t not in removed],
        "tags_complete": True,
    }


def _ok_adapter(enabled):
    def ready(intent, now_ms, state, *, changed=True):
        return {"name": intent["args"]["name"], "enabled": enabled, "changed": changed}

    return ready


def _ok_adapter_restart(intent, now_ms, state):
    return {"name": intent["args"]["name"], "restarted_at_ms": now_ms}


def _ok_notify(intent, now_ms, state, *, notification_id=None):
    return {"notification_id": notification_id or _uuid(intent, "notification")}


def _ok_mail_quarantine(intent, now_ms, state, *, action_id=None, result="pending"):
    return {
        "msg_uuid": intent["args"]["msg_uuid"],
        "action_id": action_id or _id(intent, "action")[:32],
        "result": result,
    }


def _ok_mail_quarantine_copies(intent, now_ms, state, *, bulk_id=None):
    return {"bulk_id": bulk_id or _id(intent, "bulk")[:32], "accepted": True}


def _ok_okta_suspend(intent, now_ms, state):
    args = intent["args"]
    return {
        **{k: args[k] for k in ("user_id", "org_id", "principal_id")},
        "revision": args["expected_revision"],
        "acknowledged": True,
    }


def _ok_quota_raise(intent, now_ms, state):
    return {"requested": intent["args"]["desired"]}


def _ok_jira_sync(intent, now_ms, state):
    link, plan = intent["args"]["link"], intent["args"]["plan"]
    from_cases = link["origin"] == "cases"
    note_id = comment_id = ""
    if link["field"] == "comment":
        peer = plan["peer_id"]
        note_id = link["source_id"] if from_cases else peer or _uuid(intent, "note")
        comment_id = (peer or "10001") if from_cases else link["source_id"]
    return {
        "cursor": str(int(plan["cursor"]) + 1),
        "origin": link["origin"],
        "field": link["field"],
        "case_revision": plan["case_revision"] if from_cases else _id(intent, "revision"),
        "jira_revision": _id(intent, "revision") if from_cases else plan["jira_revision"],
        "note_id": note_id,
        "comment_id": comment_id,
        "content_sha256": plan["content_sha256"],
    }


READY: dict[str, Callable[..., dict[str, Any]]] = {
    "adapter.disable@3": _ok_adapter(False),
    "adapter.enable@3": _ok_adapter(True),
    "adapter.restart@1": _ok_adapter_restart,
    "cases.add_entity@1": _ok_case_add_entity,
    "cases.create@2": _ok_case_create,
    "cases.link@1": _ok_case_link,
    "cases.merge@2": _ok_case_merge,
    "cases.note@2": _ok_case_note,
    "cases.update@2": _ok_case_update,
    "extension.request@1": _ok_extension,
    "http.send@1": _ok_http_send,
    "jira.sync@1": _ok_jira_sync,
    "mail.quarantine@2": _ok_mail_quarantine,
    "mail.quarantine_copies@2": _ok_mail_quarantine_copies,
    "notify.fleet@1": _ok_notify,
    "notify.person@1": _ok_notify,
    "notify.person@2": _ok_notify,
    "okta.suspend@1": _ok_okta_suspend,
    "quota.sensor_raise@1": _ok_quota_raise,
    "sensor.isolate@1": _ok_isolation(True),
    "sensor.rejoin@1": _ok_isolation(False),
    "sensor.tag@1": _ok_sensor_tag,
}


def ready_fields(operation: str) -> list[str]:
    """The fields that a test may choose in the ready answer of an effect"""
    return [p.name for p in inspect.signature(READY[operation]).parameters.values() if p.kind is p.KEYWORD_ONLY]


def ready_answer(operation: str, fields: dict[str, Any], state: _Ready, now: Callable[[], int]) -> Callable[..., Any]:
    """A fake for an effect that answers each intent as the platform does when it worked.

    Raises:
        ValueError: No such effect, or a field that its answer does not take.
    """
    if operation not in READY:
        kind = CATALOG["operations"].get(operation, {}).get("kind")
        why = "is a read: set fakes.reads[alias]" if kind == "read" else "is not an effect"
        raise ValueError(f"{operation!r} {why}. Fakes.ok answers {', '.join(sorted(READY))}")
    known = ready_fields(operation)
    if unknown := sorted(set(fields) - set(known)):
        raise ValueError(
            f"Fakes.ok({operation!r}) has no field {', '.join(unknown)}: "
            + (f"it takes {', '.join(known)}" if known else "it takes none")
            + ". The rest of the answer comes from the request"
        )

    def answer(intent: dict[str, Any]) -> Any:
        if intent.get("callback"):
            raise ValueError(
                f"this {operation} has a callback, so its answer is what the service calls back with: "
                f"set fakes.effects[{operation!r}] to that"
            )
        return READY[operation](intent, now(), state, **fields)

    return answer
