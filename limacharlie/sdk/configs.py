"""Configuration Sync (IaC) SDK for LimaCharlie v2."""

from __future__ import annotations

import os
import glob as glob_module
import re
from typing import Any, TYPE_CHECKING

import yaml

from ..errors import ApiError, LimaCharlieError, ValidationError, policy_warnings
from . import _home_orgs

if TYPE_CHECKING:
    from .organization import Organization


class _ConfigLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys while retaining normal YAML merges and aliases."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            keys = set()
            for key, _ in node.value:
                if key.tag == "tag:yaml.org,2002:merge":
                    continue
                name = self.construct_object(key)
                if isinstance(name, str):
                    if name in keys:
                        raise yaml.constructor.ConstructorError(
                            problem=f"duplicate key {name[:128]!r}", problem_mark=key.start_mark
                        )
                    keys.add(name)
        return super().construct_mapping(node, deep)


def _load_yaml(path: str) -> Any:
    """Parse one config file. A refusal says where the problem is, and never repeats a value."""
    try:
        with open(path, "rb") as f:
            return yaml.load(f.read().decode(), Loader=_ConfigLoader)
    except UnicodeError:
        raise ValidationError(f"Invalid sync configuration: {path} is not UTF-8 text") from None
    except (yaml.YAMLError, ValueError) as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"{path}:{mark.line + 1}:{mark.column + 1}" if mark is not None else path
        problem = getattr(exc, "problem", None) or ""
        if not problem.startswith("duplicate key "):
            problem = "not valid YAML"
        raise ValidationError(f"Invalid sync configuration: {where}: {problem}") from None


class SyncError(str):
    """A record a sync push did not apply, printable and with its fields kept.

    The text reads ``hive=x key=y operation=add code=c ... : <message>``.
    ``details`` holds every field the server named, the message under
    ``error``; ``error_code``, ``reason_code``, ``field`` and ``message`` are
    also attributes (``None`` when absent).
    """

    _FIELDS = ("hive", "key", "operation", "type", "name", "code",
               "error_code", "reason_code", "field")

    def __new__(cls, record: dict[str, Any]):
        details = {key: record[key] for key in cls._FIELDS
                   if isinstance(record.get(key), str) and record[key]}
        text = " ".join(f"{key}={value}" for key, value in details.items())
        message = record.get("error")
        message = message if isinstance(message, str) and message else None
        if message:
            details["error"] = message
            text = f"{text} : {message}" if text else message
        error = super().__new__(cls, text)
        error.details = details
        error.error_code = details.get("error_code")
        error.reason_code = details.get("reason_code")
        error.field = details.get("field")
        error.message = message
        return error


def _record_errors(records: Any) -> list[str]:
    """Turn the records a push did not apply into printable errors.

    A record that names a ``hive`` or ``key``, or carries an ``error_code``,
    ``reason_code`` or ``field``, becomes a SyncError that keeps them and the
    server's message. Any other record is shown by its message.
    """
    out: list[str] = []
    for err in records if isinstance(records, list) else []:
        if isinstance(err, str):
            out.append(err)
        elif isinstance(err, dict):
            if any(err.get(k) for k in ("hive", "key", "error_code", "reason_code", "field")):
                out.append(SyncError(err))
            else:
                out.append(str(err.get("error", err)))
        else:
            out.append(str(err))
    return out


def _describe_skipped(rec: Any) -> str:
    """One record a push held back because a record it depends on failed."""
    if not isinstance(rec, dict):
        return str(rec)
    text = f"{rec.get('hive') or ''}/{rec.get('key') or ''}"
    if rec.get("operation"):
        text += f" ({rec['operation']})"
    depends = rec.get("depends_on")
    if isinstance(depends, list) and depends:
        text += " held back by " + ", ".join(str(d) for d in depends)
    return text


# One refused record in the Infrastructure extension's error text:
# "hive/key op: CODE (field): message", field and message optional.
_REFUSED_LINE = re.compile(
    r"(?P<hive>[^/\s]+)/(?P<key>.+?) (?P<operation>add|update|remove): (?P<code>[^\s:()]+)"
    r"(?: \((?P<field>.*?)\))?(?:: (?P<error>.*))?")
_PUSH_REFUSED = "push refused "
# A line about a record that the push did write: "warning: hive/key: message".
_WARNING_LINE = "warning: "
_WARNED_LINE = re.compile(_WARNING_LINE + r"(?P<hive>[^/\s]+)/(?P<key>.+?): (?P<message>.+)")


def _push_refusal(err: ApiError) -> str | None:
    """The extension's text for a push the API refused records of, if err is one."""
    body = err.response_body
    text = body.get("error") if isinstance(body, dict) else None
    # The extension manager forwards the extension's error behind its code, and may put its own before it.
    codes = re.match(r"(?:lc_error_code:EXTENSION_REQUEST_ERROR - )?lc_error_code:EXTENSION_ERROR - ", text) if isinstance(text, str) else None
    if codes is None or not text.startswith(_PUSH_REFUSED, codes.end()):
        return None
    return text[codes.end():]


def _refused_records(text: str) -> list[str]:
    """The records named in a push refusal text, one per line after the first.

    A line in the ``hive/key op: CODE (field): message`` form becomes a
    SyncError that keeps those fields; any other non-empty line is kept as
    a plain string. A ``warning:`` line is about a record that was written,
    so it is left out: the reason has it. Only ``\\n`` separates lines: a message may hold other
    line or paragraph separators.
    """
    out: list[str] = []
    for line in text.split("\n")[1:]:
        match = _REFUSED_LINE.fullmatch(line)
        if match:
            out.append(SyncError({k: v for k, v in match.groupdict().items() if v}))
        elif line.strip() and not line.startswith(_WARNING_LINE):
            out.append(line)
    return out


def _refusal_warnings(text: str) -> list[dict[str, str]]:
    """The warnings in a push refusal text about records that were written. It has no code and no field of them"""
    found = (_WARNED_LINE.fullmatch(line) for line in text.split("\n")[1:])
    return policy_warnings({"warnings": [match.groupdict() for match in found if match]})


class SyncFailedError(ApiError, ValidationError):
    """A sync the server stopped, with its reason and the records it refused.

    It is an ``ApiError``, as a refused push was before, and keeps its exit
    code (1), ``status_code`` and ``response_body``.

    Attributes:
        reason: The server's error text. For a push the API refused records
            of, it names each of them (``hive/key op: CODE (field): message``).
        errors: The refused records as SyncError strings, parsed from the
            reason or read from the response; empty when neither names them.
        skipped: The records held back by a refused one, when the response
            lists them.
        ops: The operations applied before the stop, as ``(op, type, name)``
            tuples, when the response lists them.
        warnings: What the server said about a workflow policy that was
            written before the stop, as in ``Configs.push``.
    """

    exit_code = ApiError.exit_code

    def __init__(self, reason: str, errors: list[str] | None = None,
                 skipped: list[str] | None = None,
                 ops: list[tuple[str, str, str]] | None = None,
                 status_code: int | None = None, response_body: Any = None,
                 warnings: list[dict[str, str]] | None = None) -> None:
        self.reason = reason
        self.warnings = list(warnings or [])
        self.errors = list(errors or [])
        self.skipped = list(skipped or [])
        self.ops = list(ops or [])
        message = f"Sync failed: {reason}"
        if self.errors and not reason.startswith(_PUSH_REFUSED):
            message += "\nRefused: " + "; ".join(self.errors)
        if self.skipped:
            message += "\nSkipped: " + "; ".join(self.skipped)
        if self.ops:
            message += "\nApplied before the stop: " + "; ".join(f"{op} {t}: {n}" for op, t, n in self.ops)
        for warning in self.warnings:
            about = f"{warning.get('hive', '')}/{warning.get('key', '')}: "
            # The message of a warning is cut and put on one line, so it can differ from the line that the reason has.
            if f"\n{_WARNING_LINE}{about}" not in reason:
                message += f"\nWarning: {about}{warning['message']}"
        ApiError.__init__(self, message, status_code=status_code, response_body=response_body,
                          suggestion="Fix the cause above, then run the sync again.")


class ConfigException(Exception):
    """Configuration file error."""
    pass


class _QuotedStrDumper(yaml.SafeDumper):
    """SafeDumper that writes every string as a double-quoted scalar.

    PyYAML implements YAML 1.1 and leaves a string unquoted whenever YAML 1.1
    would read it back as a string. ext-infrastructure parses the pushed
    config with gopkg.in/yaml.v3, which applies YAML 1.2 rules, where some of
    those bare strings are numbers: ``0308``, ``0129``, ``1e3`` and ``0o17``
    would be stored in the hive as 308, 129, 1000 and 15. A double-quoted
    scalar is a string under every YAML version. Every other type is written
    exactly as ``yaml.safe_dump`` writes it.
    """


def _represent_quoted_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"')


_QuotedStrDumper.add_representer(str, _represent_quoted_str)


def _dump_push_config(config: dict[str, Any]) -> str:
    """Serialize a config for ext-infrastructure's ``push`` action.

    Args:
        config: Dict of configuration data to push.

    Returns:
        str: The config as a YAML document with every string double-quoted.
    """
    return yaml.dump(config, Dumper=_QuotedStrDumper, version=(1, 1))


# Upper bound on the nodes a single config file may expand to once YAML
# aliases are unshared; stops "billion laughs" files from exhausting memory.
_MAX_CONFIG_NODES = 1_000_000


def _unalias(value: Any, _path: tuple[int, ...] = (), _budget: list[int] | None = None) -> Any:
    """Rebuild dicts and lists so no object appears twice in the result.

    YAML anchors and aliases load as one shared object. Merging updates maps
    and lists in place, so a shared object would change in several places at
    once. (``copy.deepcopy`` keeps shared references shared, so it can't be
    used for this.)

    Raises:
        ConfigException: If the file contains a self-referencing anchor, or
            expands to more than ``_MAX_CONFIG_NODES`` nodes.
    """
    if not isinstance(value, (dict, list)):
        return value
    if _budget is None:
        _budget = [_MAX_CONFIG_NODES]
    _budget[0] -= 1 + len(value)
    if _budget[0] < 0:
        raise ConfigException("Config file is too large once YAML aliases are expanded.")
    if id(value) in _path:
        raise ConfigException("Config file contains a self-referencing YAML anchor.")
    path = _path + (id(value),)
    if isinstance(value, dict):
        return {k: _unalias(v, path, _budget) for k, v in value.items()}
    return [_unalias(v, path, _budget) for v in value]


# Categories whose top-level keys hold maps that are merged one level deeper
# (hive name -> records, exfil section -> entries, yara rules/sources).
_NESTED_MERGE_CATEGORIES = frozenset({"hives", "exfil", "yara"})


def workflow_package_notes(config_file: str) -> list[str]:
    """Say which workflows of a config file have a draft and a policy on different packages.

    The policy decides what runs. A draft on another package is right while a
    new release waits, and a mistake when somebody changed only one of the two.

    Args:
        config_file: Path to the config file, with its includes.

    Returns:
        list: One sentence for each workflow.
    """
    config, _ = Configs(None)._load_effective_config(config_file)  # type: ignore[arg-type]
    hives = config.get("hives")
    drafts, policies = (
        found if isinstance(found := hives.get(hive), dict) else {} for hive in ("workflow", "workflow_policy")
    ) if isinstance(hives, dict) else ({}, {})

    def package(record: Any) -> str | None:
        data = record.get("data") if isinstance(record, dict) else None
        pin = data.get("package_sha256") if isinstance(data, dict) else None
        return pin if isinstance(pin, str) else None

    return [
        f"{name}: the draft has package {draft[:12]} and the policy {policy[:12]}, which is the one that runs"
        for name in drafts
        if (draft := package(drafts[name])) and (policy := package(policies.get(name))) and draft != policy
    ]


class Configs:
    """Infrastructure-as-Code: fetch and push org configuration.

    Uses the ext-infrastructure extension to sync outputs, integrity, exfil,
    artifact, extensions, resources, org values, hives, installation keys,
    and YARA rules.

    D&R rules and FP rules should be synced via their respective hives
    (dr-general, dr-managed, dr-service, fp) rather than the legacy
    sync_dr / sync_fp flags.
    """

    CONF_VERSION = 3

    CONFIG_ROOTS = {
        "outputs", "extensions", "resources", "integrity",
        "exfil", "artifact", "org-value", "hives",
        "installation_keys", "yara",
        # Legacy categories, still merged from includes like the Go SDK does.
        "rules", "fps",
    }

    # All known hive names that can be synced.
    ALL_HIVES = {
        "cloudsec_policy",
        "cloudsec_provider",
        "cloudsec_query",
        "cloudsec_code_rule",
        "mailsec_provider",
        "acl",
        "dr-general",
        "dr-mail",
        "mailsec_policy",
        "endpoint_control_policy",
        "endpoint_control_rule",
        # Replaced by Endpoint Control, and synced as long as the API has them.
        "app_control_policy",
        "app_control_rule",
        "host_posture_rule",
        "dr-managed",
        "dr-service",
        "fp",
        "cloud_sensor",
        "extension_config",
        "yara",
        "lookup",
        "secret",
        "query",
        "playbook",
        "ai_agent",
        "ai_skill",
        "ai_memory",
        "external_adapter",
    }

    # Hives that can be synced only when named: no "sync everything" selection
    # includes them (see _EXPLICIT_HIVE_FLAG_MAP in commands/sync.py).
    EXPLICIT_HIVES = {
        "workflow",
        "workflow_policy",
        "workflow_connection",
        "workflow_library",
        "workflow_table",
    }

    @staticmethod
    def _push_results(ops: Any) -> tuple[list[tuple[str, str, str]], list[str]]:
        results: list[tuple[str, str, str]] = []
        errors: list[str] = []
        for op in ops if isinstance(ops, list) else []:
            if not isinstance(op, dict):
                continue
            if op.get("error_code") or op.get("reason_code"):
                errors.append(SyncError(op))
            elif op.get("is_added"):
                results.append(("+", op["type"], op["name"]))
            elif op.get("is_removed"):
                results.append(("-", op["type"], op["name"]))
            else:
                results.append(("=", op["type"], op["name"]))
        return results, errors

    @classmethod
    def _sync_response(cls, envelope, *, push):
        from ..errors import ValidationError

        # A transport success can carry an application error. Do not turn
        # failures into empty backups or a successful no-op restore.
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if isinstance(envelope, dict) and envelope.get("error"):
            if push and isinstance(data, dict):
                skipped = data.get("skipped")
                raise SyncFailedError(
                    str(envelope["error"]), _record_errors(data.get("errors")),
                    [_describe_skipped(r) for r in skipped] if isinstance(skipped, list) else [],
                    cls._push_results(data.get("ops"))[0], warnings=policy_warnings(data))
            raise SyncFailedError(str(envelope["error"]))
        if (not isinstance(envelope, dict) or envelope.get("retry")
                or not isinstance(data, dict)):
            raise ValidationError("Sync did not return a successful response")
        if push:
            if any(data.get(k) is not None and not isinstance(data[k], list)
                   for k in ("ops", "errors", "skipped")):
                raise ValidationError("Incomplete sync response")
        elif not isinstance(data.get("org"), dict):
            raise ValidationError("Missing organization in sync response")
        return data

    @classmethod
    def _selected(cls, config, selected):
        hives = config.get("hives") if isinstance(config, dict) else None
        if not isinstance(hives, dict):
            return config
        # Keep unselected grants out of the transmitted document even when a
        # whole-org backup is reused as input to a source-only push.
        return {**config, "hives": {k: v for k, v in hives.items()
                                    if k not in cls.EXPLICIT_HIVES or selected.get(k) is True}}

    def __init__(self, org: Organization) -> None:
        """Create a Configs instance.

        Args:
            org: Organization SDK object.
        """
        self._org = org

    def fetch(self, sync_outputs: bool = False,
              sync_integrity: bool = False, sync_artifact: bool = False, sync_exfil: bool = False,
              sync_resources: bool = False, sync_extensions: bool = False, sync_org_values: bool = False,
              sync_hives: dict[str, bool] | None = None, sync_installation_keys: bool = False,
              sync_yara: bool = False, skip_unauthorized_hives: bool = False) -> dict[str, Any]:
        """Fetch the current org configuration from the cloud.

        Args:
            sync_outputs: Fetch outputs.
            sync_integrity: Fetch integrity rules.
            sync_artifact: Fetch artifact/logging rules.
            sync_exfil: Fetch exfil rules.
            sync_resources: Fetch resource subscriptions.
            sync_extensions: Fetch extension subscriptions.
            sync_org_values: Fetch org config values.
            sync_hives: Dict of hive names to sync (e.g., {"dr-general": True}).
            sync_installation_keys: Fetch installation keys.
            sync_yara: Fetch YARA rules and sources.
            skip_unauthorized_hives: Skip hives the caller lacks permission
                for instead of failing. Use fetch_with_report() to learn
                which hives were skipped.

        Returns:
            dict: The org configuration.
        """
        return self.fetch_with_report(
            sync_outputs=sync_outputs, sync_integrity=sync_integrity,
            sync_artifact=sync_artifact, sync_exfil=sync_exfil,
            sync_resources=sync_resources, sync_extensions=sync_extensions,
            sync_org_values=sync_org_values, sync_hives=sync_hives,
            sync_installation_keys=sync_installation_keys, sync_yara=sync_yara,
            skip_unauthorized_hives=skip_unauthorized_hives,
        )["org"]

    def fetch_with_report(self, sync_outputs: bool = False,
                          sync_integrity: bool = False, sync_artifact: bool = False, sync_exfil: bool = False,
                          sync_resources: bool = False, sync_extensions: bool = False, sync_org_values: bool = False,
                          sync_hives: dict[str, bool] | None = None, sync_installation_keys: bool = False,
                          sync_yara: bool = False, skip_unauthorized_hives: bool = False) -> dict[str, Any]:
        """Fetch the org configuration and report any hives that were skipped.

        Args:
            sync_outputs: Fetch outputs.
            sync_integrity: Fetch integrity rules.
            sync_artifact: Fetch artifact/logging rules.
            sync_exfil: Fetch exfil rules.
            sync_resources: Fetch resource subscriptions.
            sync_extensions: Fetch extension subscriptions.
            sync_org_values: Fetch org config values.
            sync_hives: Dict of hive names to sync (e.g., {"dr-general": True}).
            sync_installation_keys: Fetch installation keys.
            sync_yara: Fetch YARA rules and sources.
            skip_unauthorized_hives: Skip hives the caller lacks permission
                for instead of failing the whole fetch.

        Returns:
            dict: ``{"org": <org configuration>, "skipped_hives": [...]}``.
                Each skipped hive is a dict with ``hive``, ``error`` and,
                when the backend names them, ``permission`` and ``reason``
                (``"unauthorized"`` or ``"unknown_hive"``; absent on older
                backends, meaning unauthorized). ``skipped_hives``
                is empty when nothing was skipped, including when the backend
                is too old to support ``skip_unauthorized_hives`` (it then
                fails on the first unreadable hive, as before).
        """
        if sync_hives is None:
            sync_hives = {}

        options: dict[str, Any] = {
            "sync_outputs": sync_outputs,
            "sync_resources": sync_resources,
            "sync_extensions": sync_extensions,
            "sync_integrity": sync_integrity,
            "sync_exfil": sync_exfil,
            "sync_artifacts": sync_artifact,
            "sync_org_values": sync_org_values,
            "sync_hives": sync_hives,
            "sync_installation_keys": sync_installation_keys,
            "sync_yara": sync_yara,
        }
        if skip_unauthorized_hives:
            options["skip_unauthorized_hives"] = True

        from .extensions import Extensions
        ext = Extensions(self._org)
        data = ext.request("ext-infrastructure", "fetch", {"options": options}, is_impersonated=True)
        data = self._sync_response(data, push=False)
        skipped = data.get("skipped_hives") or []
        return {
            "org": self._selected(data.get("org", {}), sync_hives),
            "skipped_hives": [s for s in skipped if isinstance(s, dict)],
        }

    def push(self, config: dict[str, Any], is_force: bool = False, is_dry_run: bool = False,
             ignore_inaccessible: bool = False,
             sync_outputs: bool = False, sync_integrity: bool = False, sync_artifact: bool = False,
             sync_exfil: bool = False, sync_resources: bool = False, sync_extensions: bool = False,
             sync_org_values: bool = False, sync_hives: dict[str, bool] | None = None,
             sync_installation_keys: bool = False, sync_yara: bool = False,
             warnings: list[dict[str, str]] | None = None) -> tuple[list[tuple[str, str, str]], list[str]]:
        """Push configuration to the org in the cloud.

        Select opt-in hives individually. Record validation and activation
        happen on the server during the ordinary Hive write.

        D&R rules that start a workflow in another organization (``org``) are
        written with a token that covers those organizations too, with only the
        permissions that saving a rule needs. It takes a user's credentials
        with ``workflow.exec`` in all of them. The D&R rules are then pushed in
        a request of their own, after the rest.

        Args:
            config: Dict of configuration data to push.
            is_force: If True, remove cloud configs not in local file.
            is_dry_run: If True, simulate without making changes.
            ignore_inaccessible: If True, skip locked resources even with force.
            sync_outputs: Push outputs.
            sync_integrity: Push integrity rules.
            sync_artifact: Push artifact/logging rules.
            sync_exfil: Push exfil rules.
            sync_resources: Push resource subscriptions.
            sync_extensions: Push extension subscriptions.
            sync_org_values: Push org config values.
            sync_hives: Dict of hive names to sync.
            sync_installation_keys: Push installation keys.
            sync_yara: Push YARA rules and sources.
            warnings: Optional list that gets what the server said about
                records that it wrote all the same, such as a workflow policy
                with a channel that does not exist: ``{"hive", "key",
                "operation", "code", "field", "message"}`` for each. They are
                not errors. Only the push that writes a record has them.

        Returns:
            tuple: (results, errors) where results is a list of
                (op_type, resource_type, name) tuples and errors is a list
                of error strings for what a successful response reports as
                not applied: its ``errors`` and ``skipped`` records and any
                operation marked with an error_code or reason_code. A record
                that names a hive or key, or carries codes, is a SyncError
                (``hive=… key=… operation=… : <message>``) with
                error_code, reason_code, field, message and details
                attributes. op_type is '+' (added), '-' (removed), or
                '=' (unchanged).

        Raises:
            SyncFailedError: The server stopped the push. It is an
                ``ApiError`` (exit code 1), as before. ``reason`` holds the
                server's text, which for a push the API refused records of
                names each of them; ``errors`` holds those records as
                SyncError strings, parsed on a best-effort basis.
            ApiError: Any other failed request.
            ValidationError: Invalid or incomplete sync response.
        """
        if sync_hives is None:
            sync_hives = {}

        if sync_hives.get("workflow_connection"):
            self._check_connections(config)
        how = {"is_dry_run": is_dry_run, "is_force": is_force, "ignore_inaccessible": ignore_inaccessible}
        sections = {
            "sync_outputs": sync_outputs,
            "sync_resources": sync_resources,
            "sync_extensions": sync_extensions,
            "sync_integrity": sync_integrity,
            "sync_exfil": sync_exfil,
            "sync_artifacts": sync_artifact,
            "sync_org_values": sync_org_values,
            "sync_installation_keys": sync_installation_keys,
            "sync_yara": sync_yara,
        }
        # A dry run writes nothing, so the server does not ask for the right in the home organizations.
        homes = () if is_dry_run else _home_orgs.home_orgs(
            self._org.oid, _home_orgs.config_rules(config, sync_hives))
        token = note = None
        if homes:
            token, note = _home_orgs.home_token(self._org.client, self._org.oid, homes)
        if token is None:
            return self._push(config, {**how, **sections, "sync_hives": sync_hives}, warnings, None, note)

        # The token for the rules can do nothing else, so the rest goes first with the client's own one.
        rules = {name: True for name in _home_orgs.RULE_HIVES if sync_hives.get(name)}
        others = {name: on for name, on in sync_hives.items() if name not in rules}
        results: list[tuple[str, str, str]] = []
        errors: list[str] = []
        has_rest = any(sections.values()) or any(others.values())
        if has_rest:
            try:
                results, errors = self._push(config, {**how, **sections, "sync_hives": others}, warnings)
            except LimaCharlieError as err:
                _home_orgs.add_line(err, "The D&R rules were not pushed: they come after the rest.")
                raise
        try:
            more = self._push(
                config, {**how, **dict.fromkeys(sections, False), "sync_hives": rules}, warnings, token, note)
        except LimaCharlieError as err:
            if has_rest:
                _home_orgs.add_line(err, "The rest of the configuration was pushed before the D&R rules" + (
                    f", except: {'; '.join(errors)}" if errors else "."))
            raise
        return results + more[0], errors + more[1]

    @staticmethod
    def _check_connections(config: Any) -> None:
        """Refuse a connection of Workflows in which YAML took a text for a date or a number, and say where"""
        from ..workflow.reads import not_text
        hives = config.get("hives") if isinstance(config, dict) else None
        records = hives.get("workflow_connection") if isinstance(hives, dict) else None
        for name, record in records.items() if isinstance(records, dict) else ():
            if isinstance(record, dict) and (wrong := not_text(record.get("data"))):
                raise ValidationError(f"hives.workflow_connection.{name}: {wrong}")

    def _push(self, config: dict[str, Any], options: dict[str, Any], warnings: list[dict[str, str]] | None,
              token: str | None = None, note: str | None = None) -> tuple[list[tuple[str, str, str]], list[str]]:
        """Send one push. The token and the note are those of _home_orgs.home_token."""
        from .extensions import Extensions
        ext = Extensions(self._org)
        request = {"config": _dump_push_config(self._selected(config, options["sync_hives"])), "options": options}
        with _home_orgs.explaining(self._org.client, note):
            try:
                data = ext.request("ext-infrastructure", "push", request, is_impersonated=True, impersonator_jwt=token)
            except ApiError as err:
                # The gateway answers a push the API refused records of with an
                # error whose text names them: keep that text and those records.
                reason = _push_refusal(err)
                if reason is None:
                    raise
                failed = SyncFailedError(reason, _refused_records(reason), status_code=err.status_code,
                                         response_body=err.response_body, warnings=_refusal_warnings(reason))
                if warnings is not None:
                    warnings.extend(failed.warnings)
                raise failed from err
            try:
                data = self._sync_response(data, push=True)
            except SyncFailedError as err:
                if warnings is not None:
                    warnings.extend(err.warnings)
                raise

        results, errors = self._push_results(data.get("ops"))
        errors.extend(_record_errors(data.get("errors")))
        # Every entry counts, so a record the server describes in a form
        # this SDK does not know still marks the push as not fully applied.
        errors.extend(_describe_skipped(r) for r in data.get("skipped") or [])
        if warnings is not None:
            warnings.extend(policy_warnings(data))
        return results, errors

    def fetch_to_file(self, file_path: str, skipped_hives: list[dict[str, Any]] | None = None,
                      **kwargs: Any) -> dict[str, Any]:
        """Fetch configuration and save to a YAML file.

        Args:
            file_path: Path to save the config file.
            skipped_hives: Optional list the skipped hives are appended to
                (see fetch_with_report()). Hives the org's region
                does not know (``reason == "unknown_hive"``) are reported on
                every fetch; unauthorized ones only when
                ``skip_unauthorized_hives=True`` is passed.
            **kwargs: Same as fetch().

        Returns:
            dict: The org configuration that was written.
        """
        report = self.fetch_with_report(**kwargs)
        config = report["org"]
        if skipped_hives is not None:
            skipped_hives.extend(report["skipped_hives"])
        with open(os.path.abspath(file_path), "wb") as f:
            f.write(yaml.safe_dump(config, default_flow_style=False, version=(1, 1)).encode())
        return config

    def push_from_file(self, file_path: str, **kwargs: Any) -> tuple[list[tuple[str, str, str]], list[str]]:
        """Load configuration from a YAML file and push it.

        Args:
            file_path: Path to the config file.
            **kwargs: Same as push() (except config).

        Returns:
            tuple: (results, errors) — same as push().
        """
        file_path = os.path.abspath(file_path)
        config, _ = self._load_effective_config(file_path)
        return self.push(config=config, **kwargs)

    def _load_effective_config(self, config_file: str) -> tuple[dict[str, Any], list[str]]:
        """Load a config file and resolve any includes.

        Args:
            config_file: Absolute path to config file.

        Returns:
            tuple: (config_dict, list_of_included_files) where the files are
                absolute paths, in processing order, without duplicates.
        """
        config_file = os.path.abspath(config_file)
        config = _unalias(_load_yaml(config_file))
        if config is None:
            config = {}
        if "version" not in config:
            raise ConfigException("Version not found in config file.")
        if self.CONF_VERSION < config["version"]:
            raise ConfigException(f"Config version {config['version']} not supported (max: {self.CONF_VERSION}).")

        context_path = os.path.dirname(config_file)
        original_path = os.getcwd()
        os.chdir(context_path)
        try:
            includes = config.get("include", [])
            if isinstance(includes, str):
                includes = [includes]

            # Includes are processed in the order they are listed, so the
            # result does not depend on filesystem or hash ordering. A glob
            # pattern expands to its matches in sorted order. A file reached
            # more than once (by several patterns, or listed twice) is only
            # processed at its first occurrence.
            ordered_includes: list[str] = []
            seen: set[str] = set()
            for pattern in includes:
                matches = sorted(glob_module.glob(pattern, recursive=True))
                if not matches and ("?" not in pattern and "*" not in pattern):
                    raise ConfigException(f"No files matched include pattern: {pattern}")
                for match in matches:
                    key = os.path.abspath(match)
                    if key in seen:
                        continue
                    seen.add(key)
                    ordered_includes.append(key)

            all_included: list[str] = []
            for include in ordered_includes:
                sub_config, sub_includes = self._load_effective_config(include)
                for included in [include, *sub_includes]:
                    if included not in all_included:
                        all_included.append(included)

                # The merge is cumulative: an include overrides the file that
                # includes it, and a later include overrides an earlier one.
                for cat in self.CONFIG_ROOTS:
                    self._merge_category(config, cat, sub_config.get(cat))
        finally:
            os.chdir(original_path)

        return config, all_included

    @staticmethod
    def _merge_category(config: dict[str, Any], cat: str, sub_cat: Any) -> None:
        """Merge one category of an included config over ``config``.

        Mirrors the Go SDK's ``OrgConfig.Merge``: the included value wins.
        Maps merge by record name (hives and exfil one level deeper, so a
        hive record or exfil event is replaced as a whole). Lists, and the
        per-name lists of ``resources``, are unions that keep first-seen
        order and drop duplicates. ``yara`` rules and sources merge by name.

        Args:
            config: The accumulated config, modified in place.
            cat: Category name.
            sub_cat: The category value from the included config, or None.
        """
        if sub_cat is None:
            return
        cur = config.get(cat)
        if isinstance(sub_cat, list):
            if cur is None:
                cur = config[cat] = []
            if not isinstance(cur, list):
                raise ConfigException(f"Cannot merge include: '{cat}' is a list in one file and a map in another.")
            for item in sub_cat:
                if item not in cur:
                    cur.append(item)
            return
        if not isinstance(sub_cat, dict):
            raise ConfigException(f"Cannot merge include: '{cat}' must be a map or a list.")
        if cur is None:
            cur = config[cat] = {}
        if not isinstance(cur, dict):
            raise ConfigException(f"Cannot merge include: '{cat}' is a map in one file and a list in another.")

        if cat in _NESTED_MERGE_CATEGORIES:
            for name, records in sub_cat.items():
                if isinstance(records, dict) and isinstance(cur.get(name), dict):
                    cur[name].update(records)
                else:
                    cur[name] = records
        elif cat == "resources":
            for name, items in sub_cat.items():
                if isinstance(items, list) and isinstance(cur.get(name), list):
                    cur[name].extend(i for i in items if i not in cur[name])
                else:
                    cur[name] = items
        else:
            cur.update(sub_cat)
