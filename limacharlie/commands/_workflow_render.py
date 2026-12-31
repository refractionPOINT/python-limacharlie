"""The `workflow render` command: the Hive records of one workflow, for one organization or for thousands.

Organizations that need values of their own have a small file each, with only
what differs. Everything is rendered from one package in one command, so no
organization keeps the release of last month because nobody copied a policy.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

import click
import yaml

from ..sdk.configs import _ConfigLoader, _dump_push_config
from ..sdk.workflows import _records
from ..workflow import package_sha256
from ..workflow.check import check_policy, check_profile, check_rules
from ..workflow.contract import loads, validate
from ..workflow.files import collect
from ..workflow.flowcheck import check_requests, check_settings
from ..workflow.toolchain import MAX_REQUEST, read_file, write_file
from . import workflow as cli

_OID = "{oid}"
# How many of the same thing a message names.
_NAMES = 5
_YAML = (".yaml", ".yml")
_CONFIG_BYTES = 16 << 20


def _is_oid(text):
    try:
        return str(uuid.UUID(text)) == text
    except ValueError:
        return False


def _merged(shared, own):
    """The shared values with those of one organization: objects merge, null removes, anything else replaces"""
    out = dict(shared)
    for key, value in own.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict):
            found = out.get(key)
            out[key] = _merged(found if isinstance(found, dict) else {}, value)
        else:
            out[key] = value
    return out


def _own_values(folder):
    """What differs for each organization, by its ID"""
    found = {}
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    for path in sorted(folder.iterdir()):
        if path.suffix != ".json" or path.name.startswith("."):
            continue
        if not _is_oid(path.stem):
            raise ValueError(f"{path}: the name must be the ID of the organization, a lowercase UUID, and .json")
        try:
            values = loads(read_file(path, MAX_REQUEST))
        except ValueError:
            raise ValueError(f"{path} is not valid JSON") from None
        if not isinstance(values, dict) or not isinstance(values.get("profile", {}), dict):
            raise ValueError(f"{path} must be an object with the fields of the policy that differ, and profile an object")
        found[path.stem] = (path, values)
    if not found:
        raise ValueError(f"{folder} has no <organization ID>.json")
    return found


def _pinned(path, name):
    """The package that a configuration file pins in the policy of this workflow, or None"""
    try:
        text = read_file(path, _CONFIG_BYTES).decode()
        if "workflow_policy" not in text or name not in text:
            return None
        found = yaml.load(text, Loader=_ConfigLoader)
        return str(found["hives"]["workflow_policy"][name]["data"]["package_sha256"])
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError, yaml.YAMLError):
        return None  # Not a policy of this workflow. Sync says what is wrong with the file.


def _files_of_organizations(pattern):
    """Every YAML file below the folders that --org-out has for organizations, also of those without values"""
    parts = Path(pattern).parts
    at = next(i for i, part in enumerate(parts) if _OID in part)
    root = Path(*parts[:at])
    named = re.compile(re.escape(parts[at]).replace(re.escape(_OID), "(.{36})"))
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        match = named.fullmatch(entry.name)
        if match is None or not _is_oid(match[1]):
            continue
        for path in sorted(entry.rglob("*")) if entry.is_dir() else (entry,):
            if path.suffix in _YAML and path.is_file() and not path.is_symlink():
                yield path


def _left_on(pattern, name, digest, written):
    """The files of organizations that pin another package for this workflow, and are not written now"""
    if pattern is None:
        return []
    ours = {path.resolve() for path in written}
    return [
        (path, pin) for path in _files_of_organizations(pattern)
        if path.resolve() not in ours and (pin := _pinned(path, name)) not in (None, digest)
    ]


def _problem(code, message, severity="error", hint=None):
    return {"code": code, "severity": severity, "message": message, **({"hint": hint} if hint else {})}


def _some(texts):
    return ", ".join(texts[:_NAMES]) + (f" and {len(texts) - _NAMES} more" if len(texts) > _NAMES else "")


def _differences(files, name, digest):
    """What --check finds: files that are not what this command writes"""
    missing, other, old = [], [], []
    for path, text in files.items():
        try:
            same = read_file(path, _CONFIG_BYTES) == text
        except (OSError, ValueError):
            missing.append(str(path))
            continue
        if not same:
            (old if _pinned(path, name) not in (None, digest) else other).append(str(path))
    hint = "Run the same command without --check, and commit what it writes."
    return [
        _problem("not_rendered", f"{len(rows)} of {len(files)} files {what}: {_some(rows)}", hint=hint)
        for rows, what in (
            (old, "are of another package, so their organizations stay on another release"),
            (other, "are not what the project, the profile and the policy say now"),
            (missing, "cannot be read"),
        ) if rows
    ]


@cli.group.command("render")
@click.argument("name")
@click.option("--project", type=Path, default=".")
@click.option("--wheels-dir", type=Path)
@click.option("--profile", default="default", show_default=True)
@click.option("--profile-file", required=True, help="One non-secret profile as JSON.")
@click.option("--policy-file", help="JSON grants and controls. Defaults to no grants.")
@click.option("--rules", type=Path, multiple=True, help=cli._RULES_HELP)
@click.option("--out", help="Destination sync YAML with both enabled records. Optional with --org-values.")
@click.option(
    "--org-values", type=Path,
    help="Folder with one <organization ID>.json for each organization that needs values of its own.",
)
@click.option("--org-out", help="Destination of these, with {oid}: orgs/{oid}/workflow-NAME.yaml")
@click.option("--check", is_flag=True, help="Write nothing, and fail when a file is not what this command writes. For CI.")
@click.option("--strict", is_flag=True, help=cli._STRICT_HELP)
@cli._command
def render(
    ctx, name, project, wheels_dir, profile, profile_file, policy_file, rules, out, org_values, org_out, check, strict,
):
    """Render two v3 Hive records offline. Pushing the enabled policy activates it.

    What the service will refuse is a warning here, in diagnostics: a grant
    that the package needs and the policy lacks, a config that does not fit
    its schema, or a rule whose inputs do not fit. workflow validate makes the
    first two errors. A name in monitor.questions that the workflow never waits
    for is an error here too: nothing is written then.

    Organizations with values of their own: keep one shared policy, and in the
    folder of --org-values one small file for each, named by its ID, with only
    what differs:

    \b
        {"max_active": 50, "monitor": {"channel": "soc-emea"},
         "profile": {"config": {"threshold": 80}}}

    Objects are merged with the shared policy, a list or value replaces it, and
    null removes it. profile is merged with --profile-file. One command renders
    the shared file and one file per organization, all with the same package,
    and writes nothing when one of them is wrong.

    A policy that somebody copied for an organization keeps its old
    package_sha256: that organization stays on the old release, and nothing
    reports an error. With --org-out this command looks for such policies in the
    folders of the organizations. It warns, and with --check it fails.
    """
    if out is None and org_values is None:
        raise ValueError("name the file to write with --out")
    if org_values is not None and org_out is None:
        raise ValueError("--org-values needs --org-out, such as orgs/{oid}/workflow-NAME.yaml")
    if org_out is not None and _OID not in org_out:
        raise ValueError("--org-out must have {oid} where the ID of the organization goes")
    if out == "-":
        raise ValueError("use a private output file")
    validate("id", name)
    validate("id", profile)
    values = cli._doc(profile_file)
    policy = cli._doc(policy_file) if policy_file else None
    digest = package_sha256(project, wheels_dir=wheels_dir)
    doc, sources = collect(Path(project), locked=False, check_suite=False)

    def checked(own_profile, own_policy):
        """What validate finds. What only the service refuses is a warning here"""
        found = [*check_profile(doc, sources, own_profile), *check_policy(doc, own_policy, own_profile, sources)]
        settings = check_settings(doc, sources, own_policy) if own_policy is not None else []
        return [*({**f, "severity": "warning"} for f in found), *settings]

    files: dict[Path, bytes] = {}
    rows: list[dict[str, Any]] = []
    found: list[dict[str, Any]] = []
    result: dict[str, Any] = {"package_sha256": digest}
    if out is not None:
        config = _records(digest, name, values, profile, policy)
        shared = config["hives"]["workflow_policy"][name]["data"]
        result["profile_sha256"] = shared["profile_sha256"]
        files[Path(out)] = _dump_push_config(config).encode()
        found += checked(values, shared if policy_file else None)
    found += [{**f, "severity": "warning"} for f in check_requests(doc, sources)]
    found += check_rules(doc, sources, name, [Path(project), *rules], policy)
    said = {f["message"] for f in found}
    own: dict[tuple[str, ...], tuple[dict[str, Any], list[str]]] = {}
    for oid, (path, differs) in (_own_values(org_values) if org_values is not None else {}).items():
        grants = {k: v for k, v in differs.items() if k != "profile"}
        own_profile, own_policy = _merged(values, differs.get("profile", {})), _merged(policy or {}, grants)
        try:
            config = _records(digest, name, own_profile, profile, own_policy)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from None
        data = config["hives"]["workflow_policy"][name]["data"]
        for f in checked(own_profile, data):
            if f["message"] not in said:
                own.setdefault((f["code"], f["message"]), (f, []))[1].append(str(path))
        to = Path(org_out.replace(_OID, oid))
        files[to] = _dump_push_config(config).encode()
        rows.append({"oid": oid, "file": str(to), "profile_sha256": data["profile_sha256"]})
    found += [{**f, "message": f"{f['message']} (in {_some(paths)})"} for f, paths in own.values()]
    if len(files) != len(rows) + (out is not None):
        raise ValueError("--out and --org-out name the same file")
    stale = _left_on(org_out, name, digest, files)
    if stale:
        texts = [f"{path} ({pin[:12]})" for path, pin in stale]
        found.append(_problem(
            "other_package",
            (f"{len(stale)} files of organizations pin" if len(stale) > 1 else "1 file of an organization pins")
            + f" another package than {digest[:12]} for {name}, which stays on another release there: {_some(texts)}",
            "error" if check else "warning",
            "Put what differs into <organization ID>.json in the folder of --org-values, and remove the copied policy.",
        ))
    if rows:
        result["orgs"] = rows
    if check:
        found += _differences(files, name, digest)
    found = cli._strictly(found, strict)
    failed = any(f["severity"] == "error" for f in found)
    if not failed and not check:
        for row in rows:
            Path(row["file"]).parent.mkdir(parents=True, exist_ok=True)
        for path, text in files.items():
            write_file(path, text)
    if failed or check:
        result = {"ok": not failed, **result}
    if found:
        result["diagnostics"] = found
        cli._explain_diagnostics(ctx, result, project)
        if failed and not check:
            cli.note(ctx, "Nothing was written.")
    return result
