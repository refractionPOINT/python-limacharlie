"""Compare a project offline with what will surround it: its policy, its profile and the D&R rules that start it.

The service makes the same comparisons, but only when a policy is written or
an event arrives, in each organization. Every finding is a diagnostic.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

from .contract import CATALOG
from .flowcheck import extension_actions
from .project import IDENTITY_PLACEHOLDER
from .shape import mismatch

# The operation of the questions under [asks]. No connection has it.
_ASK = "ai.ask@1"
# What a question may use besides its files, its data and its answer, and the data that a drafted limit has room for.
_ASK_ADDED_TOKENS, _ASK_DATA_TOKENS = 2048, 16384
# Adapters that act with the policy's identity. Any other takes a connection record of the profile.
PLATFORM_ADAPTERS = ("lc@1", "cases@1", "feedback@1")
_START_FIELDS = {
    "manual": "allow_manual", "schedule": "allow_schedule", "subflow": "allow_subflow", "dr": "dr_rules",
    "webhook": "webhook_secret",
}
# What a rule can read at the top of what it matches, by the target of the rule. An alert has not all of them.
# Other targets have another form for each kind of event.
_LIVE_FIELDS = {
    "detection": (
        "author", "cat", "detect", "detect_data", "detect_id", "detect_mtd", "gen_time", "link", "mtd", "priority",
        "routing", "rule_tags", "source", "source_rule",
    ),
    "edr": ("event", "routing"),
}
# These are added when an alert or event is stored, so everybody sees them there, and no rule does.
_STORED_FIELDS = {"detection": ("namespace", "ts"), "edr": ("ts",)}
_INSTEAD = {
    ("detection", "ts"): "Use gen_time, the time of the alert, or routing/event_time, the time of its event.",
    ("detection", "event"): "The event of an alert is under detect: write detect/event.",
    ("edr", "ts"): "Use routing/event_time.",
    ("edr", "detect"): "A rule on events reads the event itself: write event.",
}
# What only some alerts have: the rule that made the alert, or what it matched, decides it. Every alert of a rule has
# a source_rule and an author.
_SOME_ALERTS = ("detect_data", "detect_mtd", "link", "mtd", "priority", "rule_tags")
# Who tests one of these picks alerts of rules that they know, and what those have cannot be seen here.
_PICKS = {"author", "cat", "detect_data", "detect_mtd", "mtd", "rule_tags", "source_rule"}
_TEXT = re.compile(r'"(?:\\.|[^"\\])*"|`[^`]*`')
# A field of the whole document in a template: .routing.hostname or $.routing.hostname, and not that of a variable.
_FIELD = re.compile(r"(?:(?<![\w.$)\]])|(?<!\w)\$)\.([A-Za-z_]\w*)")
_ROOT_FIELD = re.compile(r"(?<!\w)\$\.([A-Za-z_]\w*)")
# An action of a template, and one that only writes a field: {{ .detect_mtd.level }}
_ACTION = re.compile(r'\{\{-?((?:"(?:\\.|[^"\\])*"|`[^`]*`|(?!\}\}).)*?)-?\}\}', re.DOTALL)
_PLAIN = re.compile(r"\s*\$?((?:\.[A-Za-z_]\w*)+)\s*")
_BLOCK = re.compile(r"\s*(if|with|range|define|block|end)\b")
_NAME = re.compile(r"[A-Za-z_]\w*")
_DRAFT = "limacharlie workflow policy draft writes the smallest policy that the project needs."
_SKIPPED_FOLDERS = {"node_modules", "venv", "__pycache__"}
_MAX_RULE_FILES = 20000
_MAX_RULE_BYTES = 8 << 20
_MAX_DEPTH = 64


def extension_grant(operation: str) -> str | None:
    """The entry that a policy's ``extensions`` needs for an operation, or None"""
    return CATALOG["operations"].get(operation, {}).get("extension")


def closest_operation(name: str) -> str | None:
    """The public operation that a misspelled name probably means"""
    known = sorted(CATALOG["operations"])
    same = [k for k in known if k.partition("@")[0] == name.partition("@")[0]]
    return (same or difflib.get_close_matches(name, known, 1, 0.7) or [None])[-1]


def _finding(code: str, message: str, severity: str = "error", hint: str | None = None) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message, **({"hint": hint} if hint else {})}


def _connections(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    found = doc.get("connections", {})
    return {k: v for k, v in sorted(found.items()) if isinstance(v, dict)} if isinstance(found, dict) else {}


def operations(doc: Mapping[str, Any]) -> list[str]:
    """The operations that a workflow.toml declares, with that of its questions to an AI"""
    asked = {_ASK} if _asks(doc) else set()
    return sorted(asked | {op for c in _connections(doc).values() for op in c.get("operations", []) if isinstance(op, str)})


def _asks(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in _table(doc, "asks").items() if isinstance(v, dict)}


def _agents(doc: Mapping[str, Any]) -> list[str]:
    """The agents that the questions name, which the profile binds to records"""
    return sorted({a["agent"] for a in _asks(doc).values() if isinstance(a.get("agent"), str)})


def _classes(doc: Mapping[str, Any]) -> list[str]:
    found = doc.get("activities", {})
    return sorted({a["class"] for a in found.values() if isinstance(a, dict) and isinstance(a.get("class"), str)})


def _table(doc: Mapping[str, Any], key: str) -> dict[str, Any]:
    found = doc.get(key, {})
    return dict(sorted(found.items())) if isinstance(found, dict) else {}


def _json_file(files: Mapping[str, bytes], path: Any) -> dict[str, Any] | None:
    try:
        found = json.loads(files[path])
    except (KeyError, TypeError, ValueError):
        return None  # The compiler says what is wrong with it.
    return found if isinstance(found, dict) else None


def check_profile(doc: Mapping[str, Any], files: Mapping[str, bytes], profile: Mapping[str, Any]) -> list[dict[str, str]]:
    """Say what a profile lacks, or has too much, for this project"""
    out = []
    schema = _json_file(files, doc.get("config"))
    if schema is not None:
        try:
            wrong = mismatch(schema, profile.get("config", {}))
        except (KeyError, TypeError, ValueError):
            wrong = None
        if wrong:
            out.append(_finding("config_invalid", f"profile: config does not fit {doc['config']}: {wrong}"))
    bound = _table(profile, "connections")
    for alias, connection in _connections(doc).items():
        adapter = connection.get("adapter")
        if adapter in PLATFORM_ADAPTERS:
            if alias in bound:
                out.append(
                    _finding(
                        "reference_invalid",
                        f"profile: connections has {alias}, and {adapter} acts with the identity of the policy: remove it",
                    )
                )
        elif not bound.get(alias):
            out.append(
                _finding(
                    "reference_invalid",
                    f"profile: connections must name the workflow_connection record for {alias}, a connection of the "
                    f"package to {adapter}",
                )
            )
    for alias in bound.keys() - _connections(doc).keys():
        out.append(_finding("reference_invalid", f"profile: connections has {alias}, which is not in the package"))
    for alias in _table(doc, "tables"):
        if not _table(profile, "tables").get(alias):
            out.append(
                _finding(
                    "reference_invalid",
                    f"profile: tables must name the workflow_table record for {alias}, a table of the package",
                )
            )
    agents = _table(profile, "agents")
    for alias in _agents(doc):
        if not agents.get(alias):
            out.append(
                _finding(
                    "reference_invalid",
                    f"profile: agents must name the ai_agent record for {alias}, an AI agent that the package asks",
                )
            )
    for alias in sorted(agents.keys() - set(_agents(doc))):
        out.append(_finding("reference_invalid", f"profile: agents has {alias}, which no question of the package names"))
    for alias in doc.get("targets", []):
        if not _table(profile, "targets").get(alias):
            out.append(_finding("reference_invalid", f"profile: targets must name the organization of {alias}"))
    if _table(profile, "children") != _table(doc, "children"):
        out.append(
            _finding(
                "reference_invalid",
                "profile: children must be exactly the child workflows of the package: "
                + json.dumps(_table(doc, "children")),
            )
        )
    return out


def _operation_gaps(doc: Mapping[str, Any], policy: Mapping[str, Any], files: Mapping[str, bytes]) -> list[str]:
    gaps = []
    granted, extensions = policy.get("operations", []), policy.get("extensions", [])
    for op in granted:
        if op not in CATALOG["operations"]:
            near = closest_operation(op) if isinstance(op, str) else None
            gaps.append(f"operations has {op}, which is not an operation" + (f": did you mean {near}?" if near else ""))
    for op in operations(doc):
        if op not in granted:
            gaps.append(f"operations must include {op}, which the package uses")
        needed = extension_grant(op)
        if needed and needed not in extensions:
            gaps.append(f"extensions must include {needed}, which {op} needs")
    for action in extension_actions(doc, files):
        if action not in extensions:
            gaps.append(f"extensions must include {action}, which the package calls")
    return gaps


def check_policy(
    doc: Mapping[str, Any],
    policy: Mapping[str, Any] | None,
    profile: Mapping[str, Any] | None = None,
    files: Mapping[str, bytes] | None = None,
) -> list[dict[str, str]]:
    """Say what a policy does not grant and this project needs.

    Args:
        doc: The parsed workflow.toml.
        policy: The grants. None when there are none yet, which is one finding.
        profile: The profile that the policy selects.
        files: The files of the project, for the actions of extensions that its flow calls.
    """
    if policy is None:
        return [_finding("grant_exceeded", "policy: it grants nothing, so nothing can start this workflow", hint=_DRAFT)]
    gaps = _operation_gaps(doc, policy, files or {})
    for name in _classes(doc):
        if name not in policy.get("activity_classes", []):
            gaps.append(f"activity_classes must include {name}, which the package uses")
    names, shared = _table(profile or {}, "connections"), _table(policy, "shared_connections")
    platform = []
    for alias, connection in _connections(doc).items():
        adapter = connection.get("adapter")
        if adapter in PLATFORM_ADAPTERS:
            platform.append(adapter)
            continue
        if alias in _table(policy, "connections"):
            gaps.append(f"connections must not have {alias}: {adapter} takes a workflow_connection record in shared_connections")
        if not shared.get(alias):
            gaps.append(f"shared_connections must name the workflow_connection record for {alias}, which the package uses")
        elif names.get(alias) and shared[alias] != names[alias]:
            gaps.append(f"shared_connections has {shared[alias]} for {alias}, and the profile has {names[alias]}")
        if adapter == "http@1" and not policy.get("http_hosts"):
            gaps.append(f"http_hosts must include the host of the connection {alias}")
    if _asks(doc):
        platform.append("the questions to an AI")
        if not _table(policy, "limits").get("ai_tokens"):
            gaps.append("limits.ai_tokens must say how many tokens one run may use, because the package asks an AI")
    for alias in _agents(doc):
        record = _table(profile or {}, "agents").get(alias)
        if not policy.get("ai_agents") or record and record not in policy["ai_agents"]:
            gaps.append(f"ai_agents must include {record or 'the ai_agent record'}, which the package asks as {alias}")
    if platform and not policy.get("identity"):
        gaps.append(f"identity must name the secret with the workflow's API key, for {' and '.join(sorted(set(platform)))}")
    for alias, access in _table(doc, "tables").items():
        name = _table(profile or {}, "tables").get(alias)
        if name and _table(policy, "tables").get(name) not in (access, "write"):
            gaps.append(f"tables must grant {access} on {name}, the record of the package's table {alias}")
    for alias in doc.get("targets", []):
        target = _table(policy, "targets").get(alias)
        oid = _table(profile or {}, "targets").get(alias)
        if not isinstance(target, dict) or oid and target.get("oid") != oid:
            gaps.append(f"targets.{alias} must name the organization that the profile binds to it")
    capture = policy.get("capture")
    for field in capture.get("fields", []) if isinstance(capture, dict) else []:
        if field not in doc.get("capture_fields", []):
            gaps.append(f"capture.fields has {field}, which is not a field that the package lets a policy capture")
    # The hint once, below the last gap.
    out = [_finding("grant_exceeded", f"policy: {gap}", hint=_DRAFT if gap is gaps[-1] else None) for gap in gaps]
    starts = {t: _START_FIELDS[t] for t in doc.get("triggers", []) if t in _START_FIELDS}
    if starts and not any(policy.get(field) for field in starts.values()):
        fields = " or ".join(starts.values())
        out.append(_finding("never_starts", f"policy: nothing starts this workflow, as {fields} is not set", "warning"))
    elif "schedule" in starts and not policy.get("allow_schedule"):
        out.append(_finding("never_starts", "policy: allow_schedule is not true, so the schedule starts nothing", "warning"))
    return out


# ---- D&R rules that start the workflow ----


def _rule_files(paths: Iterable[Path]) -> Iterator[Path]:
    """The YAML files under some paths: no links, and none of a hidden or a dependency folder"""
    count = 0
    for path in paths:
        if not path.exists():
            raise ValueError(f"there is no file or folder {path}")
        found: Iterable[tuple[str, list[str], list[str]]] = os.walk(path)
        if path.is_file():
            found = [(str(path.parent), [], [path.name])]
        for folder, folders, names in found:
            folders[:] = sorted(f for f in folders if not f.startswith(".") and f not in _SKIPPED_FOLDERS)
            for name in sorted(names):
                file = Path(folder, name)
                if not name.endswith((".yaml", ".yml")) or file.is_symlink() or not file.is_file():
                    continue
                count += 1
                if count > _MAX_RULE_FILES:
                    raise ValueError(f"more than {_MAX_RULE_FILES} YAML files: name the folder of the rules")
                yield file


def _starts(
    value: Any, trail: tuple[str, ...] = (), detect: dict[str, Any] | None = None
) -> Iterator[tuple[tuple[str, ...], dict[str, Any], dict[str, Any] | None]]:
    """Every ``start workflow`` action in a document, with the keys that lead to it and the detection of its rule"""
    if len(trail) > _MAX_DEPTH:
        return
    if isinstance(value, dict):
        if value.get("action") == "start workflow":
            yield trail, value, detect
            return
        if isinstance(value.get("detect"), dict) and "respond" in value:
            detect = value["detect"]
        for key, item in value.items():
            yield from _starts(item, (*trail, str(key)), detect)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _starts(item, (*trail, str(i)), detect)


def _rule_name(trail: tuple[str, ...]) -> str | None:
    """The name of a rule of a sync file, as ``dr_rules`` has it: ``general.my-rule``"""
    if "hives" in trail:
        hive, *rest = trail[trail.index("hives") + 1 :] or ("",)
        if hive.startswith("dr-") and rest:
            return f"{hive[3:]}.{rest[0]}"
    return None


def _wrong_input(schema: dict[str, Any], value: Any, at: str = "") -> str | None:
    """Say why what a rule renders cannot fit a schema, or None"""
    if isinstance(value, dict) and value.keys() == {"$path"}:
        return None  # A value of the event, with the type that it has there.
    if isinstance(value, str) and "{{" in value:
        if schema["type"] == "string":
            return None
        return (
            f"{at or 'inputs'} is a template, which always gives a text, and the schema has the type {schema['type']}: "
            "use {$path: event/FIELD} for the value as it is"
        )
    if isinstance(value, dict) and schema["type"] == "object":
        declared = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                return f"{at}/{name} is missing"
        for name, item in value.items():
            if name not in declared:
                if schema.get("additionalProperties") is True:
                    continue
                return f"{at}/{name} is not a declared property"
            if wrong := _wrong_input(declared[name], item, f"{at}/{name}"):
                return wrong
        return None
    if isinstance(value, list) and schema["type"] == "array":
        if len(value) > schema.get("maxItems", len(value)):
            return f"{at} has more than {schema['maxItems']} items"
        return next((w for i, item in enumerate(value) if (w := _wrong_input(schema["items"], item, f"{at}/{i}"))), None)
    return mismatch(schema, value, at)


def _read_fields(value: Any, at: str) -> Iterator[tuple[str, str, bool]]:
    """What an action reads at the top of the document: (where, field, whether with ``$path``)"""
    if isinstance(value, dict):
        if value.keys() == {"$path"}:
            if isinstance(value["$path"], str):
                yield at, value["$path"].partition("/")[0].partition("[")[0], True
            return
        for name, item in value.items():
            yield from _read_fields(item, f"{at}/{name}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _read_fields(item, f"{at}/{i}")
    elif isinstance(value, str):
        code = " ".join(_TEXT.sub("_", part.partition("}}")[0]) for part in value.split("{{")[1:])
        # Inside these the dot is something else.
        moved = re.search(r"\b(?:with|range|define|block|template)\b", code)
        for field in dict.fromkeys((_ROOT_FIELD if moved else _FIELD).findall(code)):
            yield at, field, False


def _bare_reads(value: Any, at: str) -> Iterator[tuple[str, tuple[str, ...], bool]]:
    """The fields that an action needs, as nothing handles that one is missing: (where, its path, whether with ``$path``)

    Only a whole ``$path``, and a template's action that is one field and is in
    no block. What a function or a condition does with a missing field differs.
    """
    if isinstance(value, dict):
        if value.keys() == {"$path"}:
            if isinstance(value["$path"], str):
                yield at, tuple(value["$path"].split("/")), True
            return
        for name, item in value.items():
            yield from _bare_reads(item, f"{at}/{name}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _bare_reads(item, f"{at}/{i}")
    elif isinstance(value, str):
        depth, seen = 0, set()
        for code in _ACTION.findall(value):
            if block := _BLOCK.match(code):
                depth += -1 if block[1] == "end" else 1
            elif depth == 0 and (field := _PLAIN.fullmatch(code)) and field[1] not in seen:
                seen.add(field[1])
                yield at, tuple(field[1][1:].split(".")), False


def _tests(detect: Any, negated: bool = False) -> Iterator[tuple[tuple[str, ...], bool]]:
    """The paths that a detection names, and whether it picks events by their value"""
    if isinstance(detect, dict):
        negated = negated or bool(detect.get("not"))
        for key, item in detect.items():
            if isinstance(item, str):
                picks = key == "path" and detect.get("op") != "exists" and not negated
                yield tuple(item.removeprefix("<<").removesuffix(">>").split("/")), picks
            else:
                yield from _tests(item, negated)
    elif isinstance(detect, list):
        for item in detect:
            yield from _tests(item, negated)


def _can_be_left_out(schema: Any, at: str) -> bool:
    """Whether the input schema takes the inputs without this one: ``inputs/source/sid``

    A list with an item that the event has no value for is left out as a whole.
    """
    optional = False
    for name in at.split("/")[1:]:
        if not isinstance(schema, dict) or schema.get("type") != "object":
            break
        optional = name not in schema.get("required", [])
        schema = schema.get("properties", {}).get(name)
    return optional


def _without(schema: Any, at: str) -> str:
    """What happens when an alert or event has no value for a part of an action"""
    if at.partition("/")[0] in ("delay", "flush"):
        return "the rule starts nothing"
    if at == "key":
        return "no run begins, because a start never runs without its key"
    if _can_be_left_out(schema, at):
        return "the run begins without that input"
    return "no run begins, because the workflow requires that input"


def _may_be_missing(action: dict[str, Any], detect: dict[str, Any] | None, schema: Any) -> Iterator[dict[str, str]]:
    """What an action needs that an alert can lack, when neither the action nor the detection of its rule handles that"""
    if detect is None or detect.get("target") != "detection":
        return
    tests = list(_tests(detect))
    if any(picks and path[0] in _PICKS for path, picks in tests):
        return
    for part, instead in (("inputs", '""'), ("key", '"none"'), ("delay", '"0s"'), ("flush", '"false"')):
        for at, path, copied in _bare_reads(action.get(part), part):
            if path[0] not in _SOME_ALERTS or any(tested[: len(path)] == path for tested, _ in tests):
                continue
            if part == "inputs" and _can_be_left_out(schema, at):
                continue
            name = "/".join(path)
            hint = f"Let the rule match only alerts that have it: op: exists, path: {name}."
            if all(_NAME.fullmatch(p) for p in path):
                way = f"'{{{{ default {instead} .{'.'.join(path)} }}}}'"
                first = f"A $path has no default, and a template has: {way}, which gives a text." if copied else f"Write {way}."
                hint = f"{first} Or let{hint[3:]}"
            if part == "inputs":
                hint += " Or take the input out of required in the input schema: the run then begins without it."
            yield _finding(
                "field_may_be_missing",
                f"{at} reads {name}, and not every alert has it: for an alert without it {_without(schema, at)}",
                "warning",
                hint,
            )


def _not_live(action: dict[str, Any], detect: dict[str, Any] | None, schema: Any) -> Iterator[dict[str, str]]:
    """What an action reads that nothing has when the rule sees it, whatever the stored copy shows"""
    target = str(detect.get("target") or "edr") if detect is not None else ""
    fields = _LIVE_FIELDS.get(target)
    if fields is None:
        return
    kind = "alert" if target == "detection" else "event"
    for part in ("inputs", "key", "delay", "flush"):
        for at, field, copied in _read_fields(action.get(part), part):
            if field in fields:
                continue
            why = f", which is added when the {kind} is stored" if field in _STORED_FIELDS[target] else ""
            then = _without(schema, at) + ("" if copied else ", unless the template has a default")
            hint = _INSTEAD.get((target, field)) or f"At the top a live {kind} has {', '.join(fields)}."
            yield _finding(
                "field_not_live",
                f"{at} reads {field}, and a live {kind} has no {field}{why}: {then}",
                "warning",
                hint,
            )


def _picks_events(detect: dict[str, Any]) -> bool:
    """Whether a rule on events says at the top of its detection which ones it is for, as the service requires"""

    def early(node: Any) -> bool:
        return isinstance(node, dict) and (node.get("op") == "is tagged" or node.get("path") == "routing/investigation_id")

    target, events, rules = detect.get("target"), detect.get("events"), detect.get("rules")
    if isinstance(target, str) and target != "edr":
        return True
    if isinstance(detect.get("event"), str) or isinstance(events, list) and all(isinstance(e, str) for e in events):
        return True
    if early(detect):
        return True
    if detect.get("op") not in ("and", "or") or not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        return False
    return bool(rules) and early(rules[0])


def _refused_when_saved(rule: str | None, detect: dict[str, Any] | None) -> Iterator[dict[str, str]]:
    """What the service refuses in a rule when somebody saves it. It checks more than this"""
    name = (rule or "").partition(".")[2]
    if detect is None or _picks_events(detect) or name.startswith("svc-") and name.endswith("-ex"):
        return
    yield _finding(
        "rule_refused",
        "the service refuses this rule when you save it, because its detection does not say at the top which events it "
        "is for: add event, for example event: json for the events of a webhook adapter, or events with a list",
        "warning",
        "It also takes a detection that starts with op: is tagged or path: routing/investigation_id, itself or as the "
        "first of the rules of an and or an or.",
    )


def start_rules(
    name: str, paths: Iterable[Path]
) -> tuple[list[tuple[str, str | None, dict[str, Any], dict[str, Any] | None]], list[str]]:
    """The D&R actions that start a workflow, and the files that cannot be read.

    Returns:
        A list of (where, the name in ``dr_rules`` if the file has it, the
        action, the detection of the rule if the file has it), and a list of
        files with such an action that are not YAML.
    """
    out, broken = [], []
    for file in _rule_files(paths):
        if file.stat().st_size > _MAX_RULE_BYTES:
            continue
        raw = file.read_bytes()
        if b"start workflow" not in raw:
            continue
        try:
            documents = list(yaml.safe_load_all(raw))
        except (yaml.YAMLError, ValueError, RecursionError):
            broken.append(str(file))
            continue
        for document in documents:
            for trail, action, detect in _starts(document):
                if action.get("workflow") == name:
                    rule = _rule_name(trail)
                    out.append((f"{file}" + (f": {rule}" if rule else ""), rule, action, detect))
    return out, broken


def check_rules(
    doc: Mapping[str, Any],
    files: Mapping[str, bytes],
    name: str,
    paths: Iterable[Path],
    policy: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Compare the rules that start this workflow with its input schema, and with what a rule can read.

    Of what the service checks when a rule is saved, this has only whether a
    rule on events names them. So a rule without a finding can still be refused.

    Args:
        doc: The parsed workflow.toml.
        files: The files of the project, for the schema.
        name: The workflow's name in the organization.
        paths: Files and folders with rules, as YAML.
        policy: The policy, to compare its ``dr_rules`` too.
    """
    found, broken = start_rules(name, paths)
    out = [_finding("rule_not_checked", f"{file} is not YAML, so its rules are not checked", "warning") for file in broken]
    if found and "dr" not in doc.get("triggers", []):
        where = found[0][0]
        out.append(_finding("rule_inputs", f'{where} starts this workflow, and triggers does not have "dr"', "warning"))
    schema = _json_file(files, doc.get("inputs"))
    seen: list[dict[str, Any]] = []
    for where, rule, action, detect in found:
        if detect is not None and not any(detect is other for other in seen):
            seen.append(detect)  # A rule can start it more than once.
            for refused in _refused_when_saved(rule, detect):
                out.append({**refused, "message": f"{where}: {refused['message']}"})
        inputs = action.get("inputs", {})
        try:
            wrong = _wrong_input(schema, {} if inputs is None else inputs) if schema is not None else None
        except (KeyError, TypeError, ValueError):
            wrong = None  # Not a value of JSON, or a schema that the compiler refuses.
        if wrong:
            out.append(_finding("rule_inputs", f"{where}: inputs does not fit {doc['inputs']}: {wrong}", "warning"))
        for read in (*_not_live(action, detect, schema), *_may_be_missing(action, detect, schema)):
            out.append({**read, "message": f"{where}: {read['message']}"})
        if rule and policy is not None and rule not in policy.get("dr_rules", []):
            out.append(_finding("rule_not_granted", f"{where}: dr_rules of the policy does not have {rule}", "warning"))
    return out


# ---- The smallest policy ----


def _ask_tokens(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> int:
    """The most that a run may use which asks each question once, with some room for data.

    The service counts a byte of what is sent as a token, before it asks.
    """
    total = 0
    for ask in _asks(doc).values():
        sent = sum(len(files.get(str(ask.get(k)), b"")) for k in ("instructions", "answer"))
        answer = ask.get("max_output_tokens")
        total += sent + _ASK_ADDED_TOKENS + _ASK_DATA_TOKENS + (answer if type(answer) is int else 0)
    return -(-total // 1000) * 1000


def draft_policy(
    doc: Mapping[str, Any],
    profile: Mapping[str, Any] | None = None,
    rules: Iterable[str] = (),
    files: Mapping[str, bytes] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The smallest grants with which this project runs, and what its author still has to fill in.

    Args:
        doc: The parsed workflow.toml.
        profile: The profile that the policy selects, for the names of its records.
        rules: The rules that may start it, as ``general.my-rule``.
        files: The files of the project, for the actions of extensions that it calls, and for how many tokens its
            questions to an AI can use.
    """
    policy: dict[str, Any] = {}
    todo = []
    triggers = doc.get("triggers", [])
    policy.update({_START_FIELDS[t]: True for t in ("manual", "schedule", "subflow") if t in triggers})
    if "dr" in triggers:
        policy["dr_rules"] = sorted(set(rules))
        if not policy["dr_rules"]:
            todo.append("dr_rules: the rules that may start it, such as general.my-rule")
    if "webhook" in triggers:
        policy["webhook_secret"] = IDENTITY_PLACEHOLDER
        todo.append("webhook_secret: the secret that the sender signs with")
    used = operations(doc)
    connections = _connections(doc)
    if _asks(doc) or any(c.get("adapter") in PLATFORM_ADAPTERS for c in connections.values()):
        policy["identity"] = IDENTITY_PLACEHOLDER
        needed = sorted({p for op in used for p in CATALOG["operations"].get(op, {}).get("permissions", [])})
        todo.append(f"identity: a secret with an API key that has {', '.join(needed)}")
        for op in used:
            for permission, without in CATALOG["operations"].get(op, {}).get("optional_permissions", {}).items():
                if permission not in needed:
                    todo[-1] += f"\n  {op} can do without {permission}. {without}"
    if used:
        policy["operations"] = used
    if extensions := sorted({*extension_actions(doc, files or {}), *(e for op in used if (e := extension_grant(op)))}):
        policy["extensions"] = extensions
    if classes := _classes(doc):
        policy["activity_classes"] = classes
    bound = profile or {}
    if agents := _agents(doc):
        records = _table(bound, "agents")
        policy["ai_agents"] = sorted({records.get(a, a) for a in agents})
        if missing := [a for a in agents if a not in records]:
            todo.append(f"ai_agents: the names of the ai_agent records for {', '.join(missing)}")
        policy["limits"] = {"ai_tokens": _ask_tokens(doc, files or {})}
        todo.append(
            "limits.ai_tokens: the most tokens that one run may use, which your AI provider bills. It is enough to ask "
            f"each question once with {_ASK_DATA_TOKENS} bytes of data: raise it for more data, more items or retries"
        )
    external = {a: c.get("adapter") for a, c in connections.items() if c.get("adapter") not in PLATFORM_ADAPTERS}
    if external:
        policy["shared_connections"] = {a: _table(bound, "connections").get(a, a) for a in external}
        if missing := [a for a in external if a not in _table(bound, "connections")]:
            todo.append(f"shared_connections: the names of the workflow_connection records for {', '.join(missing)}")
    if "http@1" in external.values():
        policy["http_hosts"] = []
        todo.append("http_hosts: the hosts of the HTTP connections")
    if tables := _table(doc, "tables"):
        names = _table(bound, "tables")
        policy["tables"] = {}
        for alias, access in tables.items():
            name = names.get(alias, alias)
            policy["tables"][name] = "write" if "write" in (access, policy["tables"].get(name)) else access
        if missing := [a for a in tables if a not in names]:
            todo.append(f"tables: the names of the workflow_table records for {', '.join(missing)}")
    if targets := doc.get("targets"):
        oids = _table(bound, "targets")
        policy["targets"] = {a: {"oid": oids.get(a, "OID"), "api_key": IDENTITY_PLACEHOLDER} for a in sorted(targets)}
        todo.append("targets: for each, the organization and the secret with an API key of it")
    return policy, todo
