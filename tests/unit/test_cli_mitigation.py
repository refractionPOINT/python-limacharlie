"""CLI tests for the mitigation group (the ext-mitigation extension).

The commands run through the real SDK layer; only the extension request is
mocked, so each test checks the exact request the extension receives, that it
is impersonated, and that nothing is sent when a guard refuses.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import get_explain


def run(args, input=None):
    return CliRunner().invoke(cli, ["--output", "json"] + args, input=input)


@pytest.fixture
def ext():
    """``ext.calls`` lists (action, data); ``ext.answers`` maps action -> answer."""
    with patch("limacharlie.commands.mitigation.Client"), \
         patch("limacharlie.commands.mitigation.Organization"), \
         patch("limacharlie.sdk.mitigation.Extensions") as ext_cls:
        state = MagicMock()
        state.calls = []
        state.answers = {}

        def request(name, action, data=None, is_impersonated=False, unwrap=False):
            assert name == "ext-mitigation"
            # Every ext-mitigation action is impersonated: without the
            # caller's JWT the extension refuses it.
            assert is_impersonated is True and unwrap is True
            state.calls.append((action, data))
            return state.answers.get(action, {})

        ext_cls.return_value.request.side_effect = request
        yield state


PROPOSAL = "p-123"
HASH = "a" * 64
DIGEST = "d" * 64
SID1 = "11111111-1111-1111-1111-111111111111"
SID2 = "22222222-2222-2222-2222-222222222222"


class TestReads:
    def test_status_maps_every_filter(self, ext):
        result = run([
            "mitigation", "status", "--id", "m1", "--state-in", "applied", "--state-in", "monitoring",
            "--hostname-prefix", "web", "--limit", "20", "--cursor", "c1",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("status", {
            "id": "m1", "states": ["applied", "monitoring"], "hostname_prefix": "web",
            "limit": 20, "cursor": "c1",
        })]

    def test_status_without_flags_sends_an_empty_request(self, ext):
        assert run(["mitigation", "status"]).exit_code == 0
        assert ext.calls == [("status", {})]

    def test_pipeline_card_refuses_column_flags(self, ext):
        result = run(["mitigation", "pipeline", "--id", "m1", "--stage", "monitoring"])
        assert result.exit_code != 0 and "--id is not used" in result.output
        assert ext.calls == []

    def test_pipeline_column(self, ext):
        assert run(["mitigation", "pipeline", "--stage", "monitoring", "--filter", "needs_you"]).exit_code == 0
        assert ext.calls == [("pipeline", {"stage": "monitoring", "filter": "needs_you"})]

    def test_proposals_state_is_checked_locally(self, ext):
        result = run(["mitigation", "proposals", "--state", "bogus"])
        assert result.exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "proposals", "--id", "m1", "--state", "monitoring"]).exit_code == 0
        assert ext.calls == [("proposals", {"id": "m1", "state": "monitoring"})]

    def test_catalog_answers_are_lists(self, ext):
        ext.answers["catalog_status"] = [{"id": "m1", "state": "new", "hash": HASH}]
        result = run(["mitigation", "catalog-status"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == [{"id": "m1", "state": "new", "hash": HASH}]
        assert ext.calls == [("catalog_status", {})]

    def test_exposure_needs_exactly_one_target(self, ext):
        assert run(["mitigation", "exposure"]).exit_code != 0
        assert run(["mitigation", "exposure", "--cve", "CVE-1", "--id", "m1"]).exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "exposure", "--cve", "CVE-2026-1"]).exit_code == 0
        assert ext.calls == [("exposure", {"cve": "CVE-2026-1"})]

    def test_exposure_summary_lists(self, ext):
        result = run([
            "mitigation", "exposure-summary", "--filter", "uncovered", "--platform", "linux",
            "--cve", "CVE-1", "--cve", "CVE-2", "--ai-state", "stuck",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("exposure_summary", {
            "filter": "uncovered", "platform": "linux", "cves": ["CVE-1", "CVE-2"], "ai_state": ["stuck"],
        })]

    def test_validate_sends_the_record(self, ext, tmp_path):
        f = tmp_path / "rec.yaml"
        f.write_text("title: x\naction:\n  type: module_block\n")
        assert run(["mitigation", "validate", "--input-file", str(f), "--id", "m1"]).exit_code == 0
        assert ext.calls == [("validate", {
            "record": {"title": "x", "action": {"type": "module_block"}}, "id": "m1",
        })]


class TestAudit:
    def test_audit_needs_hosts(self, ext):
        assert run(["mitigation", "audit", "--id", "m1"]).exit_code != 0
        assert ext.calls == []

    def test_audit(self, ext):
        result = run(["mitigation", "audit", "--id", "m1", "--sid", SID1, "--enforcement", "monitor"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("audit", {"id": "m1", "sids": [SID1], "enforcement": "monitor"})]


class TestPropose:
    def test_requires_an_explicit_target(self, ext):
        result = run(["mitigation", "propose", "--id", "m1"])
        assert result.exit_code != 0 and "Choose the hosts" in result.output
        result = run(["mitigation", "propose", "--id", "m1", "--sid", SID1, "--all-exposed", "--confirm"])
        assert result.exit_code != 0
        assert ext.calls == []

    def test_named_hosts_need_no_confirm(self, ext):
        result = run([
            "mitigation", "propose", "--id", "m1", "--sid", SID1, "--canary", SID1,
            "--enforcement", "monitor", "--monitor-for", "2h", "--note", "test",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("propose", {
            "id": "m1", "sids": [SID1], "canaries": [SID1], "note": "test",
            "enforcement": "monitor", "monitor_for": "2h",
        })]

    def test_all_exposed_requires_confirm(self, ext):
        result = run(["mitigation", "propose", "--id", "m1", "--all-exposed"])
        assert result.exit_code != 0 and "--confirm" in result.output
        assert ext.calls == []
        assert run(["mitigation", "propose", "--id", "m1", "--all-exposed", "--confirm"]).exit_code == 0
        # Every exposed host is an empty sids list on the wire.
        assert ext.calls == [("propose", {"id": "m1"})]

    def test_dry_run_of_all_exposed_needs_no_confirm(self, ext):
        assert run(["mitigation", "propose", "--id", "m1", "--all-exposed", "--dry-run"]).exit_code == 0
        assert ext.calls == [("propose", {"id": "m1", "dry_run": True})]

    def test_auto_excluded(self, ext):
        assert run(["mitigation", "propose", "--id", "m1", "--auto-excluded"]).exit_code != 0
        assert run(["mitigation", "propose", "--id", "m1", "--auto-excluded", "--replaces", "p0",
                    "--confirm"]).exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "propose", "--id", "m1", "--auto-excluded", "--confirm"]).exit_code == 0
        assert ext.calls == [("propose", {"id": "m1", "auto_excluded": True})]

    def test_in_scope(self, ext):
        assert run(["mitigation", "propose", "--id", "m1", "--in-scope"]).exit_code != 0
        for other in (["--sid", SID1], ["--all-exposed"], ["--auto-excluded"], ["--replaces", "p0"]):
            assert run(["mitigation", "propose", "--id", "m1", "--in-scope", "--confirm", *other]).exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "propose", "--id", "m1", "--in-scope", "--dry-run"]).exit_code == 0
        assert run(["mitigation", "propose", "--id", "m1", "--in-scope", "--confirm"]).exit_code == 0
        assert ext.calls == [
            ("propose", {"id": "m1", "in_scope": True, "dry_run": True}),
            ("propose", {"id": "m1", "in_scope": True}),
        ]

    def test_exclude_sid_needs_replaces(self, ext):
        assert run(["mitigation", "propose", "--id", "m1", "--sid", SID1, "--exclude-sid", SID2]).exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "propose", "--id", "m1", "--sid", SID1, "--replaces", "p0",
                    "--exclude-sid", SID2]).exit_code == 0
        assert ext.calls == [("propose", {"id": "m1", "sids": [SID1], "replaces": "p0", "exclude_sids": [SID2]})]


class TestDecisions:
    def test_approve_needs_hash_digest_and_confirm(self, ext):
        assert run(["mitigation", "approve", "--proposal-id", PROPOSAL, "--hash", HASH, "--confirm"]).exit_code != 0
        result = run(["mitigation", "approve", "--proposal-id", PROPOSAL, "--hash", HASH, "--digest", DIGEST])
        assert result.exit_code != 0 and "--confirm" in result.output
        assert ext.calls == []

    def test_approve(self, ext):
        result = run([
            "mitigation", "approve", "--proposal-id", PROPOSAL, "--hash", HASH, "--digest", DIGEST,
            "--enforcement", "monitor", "--note", "ok", "--confirm",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("approve", {
            "proposal_id": PROPOSAL, "hash": HASH, "digest": DIGEST, "note": "ok", "enforcement": "monitor",
        })]

    def test_reject(self, ext):
        assert run(["mitigation", "reject", "--proposal-id", PROPOSAL, "--hash", HASH, "--digest", DIGEST]).exit_code == 0
        assert ext.calls == [("reject", {"proposal_id": PROPOSAL, "hash": HASH, "digest": DIGEST})]


class TestMonitorAndPromote:
    def test_test_monitor_bounds(self, ext):
        many = []
        for i in range(21):
            many += ["--sid", f"s{i}"]
        assert run(["mitigation", "test-monitor", "--id", "m1"] + many).exit_code != 0
        assert ext.calls == []
        assert run(["mitigation", "test-monitor", "--id", "m1", "--sid", SID1]).exit_code == 0
        assert ext.calls == [("test_monitor", {"id": "m1", "sids": [SID1]})]

    def test_promote_requires_one_target_and_confirm(self, ext):
        base = ["mitigation", "promote", "--proposal-id", PROPOSAL, "--hash", HASH]
        assert run(base + ["--confirm"]).exit_code != 0
        assert run(base + ["--sid", SID1, "--include", "clean", "--confirm"]).exit_code != 0
        result = run(base + ["--include", "clean"])
        assert result.exit_code != 0 and "--confirm" in result.output
        assert ext.calls == []

    def test_promote_hosts_with_no_holds(self, ext):
        result = run(["mitigation", "promote", "--proposal-id", PROPOSAL, "--hash", HASH,
                      "--sid", SID1, "--expect-no-holds", "--confirm"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("promote", {
            "proposal_id": PROPOSAL, "hash": HASH, "sids": [SID1], "expect_holds": [],
        })]

    def test_promote_with_holds_file(self, ext, tmp_path):
        f = tmp_path / "holds.json"
        holds = [{"kind": "ai_review", "review_id": "r1", "proposal_id": PROPOSAL}]
        f.write_text(json.dumps(holds))
        result = run(["mitigation", "promote", "--proposal-id", PROPOSAL, "--hash", HASH,
                      "--include", "clean", "--expect-holds-file", str(f), "--confirm"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("promote", {
            "proposal_id": PROPOSAL, "hash": HASH, "include": "clean", "expect_holds": holds,
        })]

    def test_promote_without_holds_flag_sends_no_comparison(self, ext):
        assert run(["mitigation", "promote", "--proposal-id", PROPOSAL, "--hash", HASH,
                    "--include", "all", "--confirm"]).exit_code == 0
        assert "expect_holds" not in ext.calls[0][1]


class TestRemove:
    def test_requires_target_and_confirm(self, ext):
        assert run(["mitigation", "remove", "--id", "m1", "--confirm"]).exit_code != 0
        assert run(["mitigation", "remove", "--id", "m1", "--sid", SID1, "--all", "--confirm"]).exit_code != 0
        result = run(["mitigation", "remove", "--id", "m1", "--all"])
        assert result.exit_code != 0 and "every host" in result.output
        assert ext.calls == []

    def test_remove_named_hosts(self, ext):
        assert run(["mitigation", "remove", "--id", "m1", "--sid", SID1, "--sid", SID2, "--confirm"]).exit_code == 0
        assert ext.calls == [("remove", {"id": "m1", "sids": [SID1, SID2]})]

    def test_remove_all_unconfirmed(self, ext):
        assert run(["mitigation", "remove", "--id", "m1", "--all", "--accept-unconfirmed", "--confirm"]).exit_code == 0
        assert ext.calls == [("remove", {"id": "m1", "all": True, "accept_unconfirmed": True})]


class TestOtherActions:
    def test_requests_and_tick(self, ext):
        assert run(["mitigation", "request-precheck", "--proposal-id", PROPOSAL]).exit_code == 0
        assert run(["mitigation", "request-draft", "--cve", "CVE-2026-1"]).exit_code == 0
        assert run(["mitigation", "tick"]).exit_code == 0
        assert run(["mitigation", "authoring-kit", "--platform", "windows"]).exit_code == 0
        assert ext.calls == [
            ("request_precheck", {"proposal_id": PROPOSAL}),
            ("request_draft", {"cve": "CVE-2026-1"}),
            ("tick", {}),
            ("authoring_kit", {"platform": "windows"}),
        ]

    def test_ai_agent_report_actions_are_not_commands(self):
        from limacharlie.commands.mitigation import group
        names = set(group.commands)
        for internal in ("draft-outcome", "review-outcome", "precheck-outcome", "activate-own-draft",
                         "process-reply", "vuln-event", "record-event"):
            assert internal not in names


class TestExplain:
    def test_every_command_has_explain_text(self):
        from limacharlie.commands.mitigation import group
        assert get_explain("mitigation")
        for name in group.commands:
            assert get_explain(f"mitigation.{name}"), f"no --ai-help for mitigation {name}"


def test_proposal_table_shows_identity_state_and_cursor(ext, monkeypatch):
    monkeypatch.setattr("limacharlie.output._term_width", lambda: 80)
    proposal = {k: "x" * 40 for k in ("approval_expires_at", "automated", "breakage", "canaries")}
    proposal.update(id="module-block", proposal_id=PROPOSAL, state="monitoring")
    ext.answers["proposals"] = {"proposals": [proposal], "cursor": "next", "empty": [], "complete": False}
    result = CliRunner().invoke(cli, ["--output", "table", "mitigation", "proposals"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split()[:3] == ["id", "state", "proposal_id"]
    assert "cursor: next" in result.output and "empty" not in result.output
    assert "complete: false" in result.output.lower()


def test_catalog_table_and_empty_proposals(ext):
    ext.answers["catalog_status"] = [{"id": "m1", "state": "new"}]
    result = CliRunner().invoke(cli, ["--output", "table", "mitigation", "catalog-status"])
    assert result.exit_code == 0 and result.output.splitlines()[0].split() == ["id", "state"]
    ext.answers["proposals"] = {"proposals": []}
    result = CliRunner().invoke(cli, ["--output", "table", "mitigation", "proposals"])
    assert result.exit_code == 0 and "proposals: []" in result.output


def test_invalid_holds_never_promote(ext, tmp_path):
    path = tmp_path / "holds.json"
    path.write_text('["invalid"]')
    args = ["mitigation", "promote", "--proposal-id", PROPOSAL, "--hash", HASH, "--sid", SID1,
            "--confirm", "--expect-holds-file", str(path)]
    result = run(args + ["--expect-no-holds"])
    assert result.exit_code != 0 and "mutually exclusive" in result.output
    result = run(args)
    assert result.exit_code != 0 and "list of holds" in result.output
    assert ext.calls == []


def test_audit_rejects_too_many_hosts(ext):
    result = run(["mitigation", "audit", "--id", "m1"] + ["--sid", SID1] * 51)
    assert result.exit_code != 0 and "At most 50" in result.output
    assert ext.calls == []


def test_validate_stdin_requires_mapping(ext):
    args = ["mitigation", "validate"]
    result = run(args, input="- not-a-record\n")
    assert result.exit_code != 0 and "mapping" in result.output
    assert ext.calls == []
    assert run(args, input="title: example\n").exit_code == 0
    assert ext.calls == [("validate", {"record": {"title": "example"}})]


# ---------------------------------------------------------------------------
# catalog-install and record (the 'mitigation' hive)
# ---------------------------------------------------------------------------

from limacharlie.errors import ApiError, PermissionDeniedError  # noqa: E402
from limacharlie.sdk.hive import HiveRecord  # noqa: E402

CAT_TAG = "lc:catalog-sha256:" + "b" * 32
CAT_DATA = {"title": "Block module x", "status": "active", "platform": "linux"}


@pytest.fixture
def rec_hive():
    with patch("limacharlie.sdk.mitigation.Hive") as hive_cls:
        mock_hive = MagicMock()
        mock_hive.set.return_value = {"success": True}
        hive_cls.return_value = mock_hive
        yield hive_cls, mock_hive


def _catalog(ext, *states):
    """Answer catalog with one record and catalog_status with ``states`` in turn."""
    ext.answers["catalog"] = [{"id": "m1", "tag": CAT_TAG, "data": CAT_DATA, "hash": "b" * 64}]
    seq = iter(states)
    ext.answers["catalog_status"] = MagicMock(side_effect=lambda: [{"id": "m1", "state": next(seq)}])


@pytest.fixture
def ext_calls_answers(ext):
    """Let catalog_status answers be computed per call."""
    def request(name, action, data=None, is_impersonated=False, unwrap=False):
        assert name == "ext-mitigation" and is_impersonated is True and unwrap is True
        ext.calls.append((action, data))
        answer = ext.answers.get(action, {})
        return answer() if isinstance(answer, MagicMock) else answer
    from limacharlie.sdk import mitigation as sdk_mod
    sdk_mod.Extensions.return_value.request.side_effect = request
    return ext


class TestCatalogInstall:
    def test_new_record_is_created_as_a_draft_create_only(self, ext_calls_answers, rec_hive):
        hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "new")
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "mitigation"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "m1"
        # Always a draft, whatever the catalog says.
        assert record.data == {**CAT_DATA, "status": "draft"}
        assert record.tags == [CAT_TAG] and record.enabled is True
        assert record.etag and record.etag.startswith("create-only")
        assert json.loads(result.output) == [{"id": "m1", "state": "new", "outcome": "installed"}]

    def test_new_record_that_appeared_meanwhile_is_left_alone(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "new")
        mock_hive.set.side_effect = ApiError("lc_error_code:ETAG_MISMATCH", status_code=400)
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)[0]["outcome"] == "exists"

    def test_update_keeps_status_and_metadata_and_swaps_the_catalog_tag(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "update_available", "update_available")
        mock_hive.get.return_value = HiveRecord(
            name="m1", data={"title": "old", "status": "active"}, enabled=False, expiry=5,
            tags=["team-a", "LC:CATALOG-SHA256:" + "0" * 32], comment="kept", etag="e1",
        )
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        record = mock_hive.set.call_args[0][0]
        assert record.data == {**CAT_DATA, "status": "active"}
        assert record.tags == ["team-a", CAT_TAG]
        assert (record.enabled, record.expiry, record.comment, record.etag) == (False, 5, "kept", "e1")
        assert json.loads(result.output)[0]["outcome"] == "updated"

    def test_state_changed_since_the_read_writes_nothing(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "update_available", "edited")
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, etag="e1")
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        mock_hive.set.assert_not_called()
        assert json.loads(result.output)[0]["outcome"] == "changed"

    def test_edited_record_needs_replace_edited(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "edited")
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out[0]["outcome"] == "refused" and "--replace-edited" in out[0]["error"]
        mock_hive.set.assert_not_called()

        _catalog(ext_calls_answers, "edited", "edited")
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, enabled=True, etag="e2")
        result = run(["mitigation", "catalog-install", "--id", "m1", "--replace-edited"])
        assert result.exit_code == 0, result.output
        assert mock_hive.set.call_args[0][0].etag == "e2"

    def test_current_record_is_not_written(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "current")
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        mock_hive.set.assert_not_called()
        assert json.loads(result.output)[0]["outcome"] == "current"

    def test_unknown_catalog_id_is_refused(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "new")
        result = run(["mitigation", "catalog-install", "--id", "nope"])
        assert result.exit_code == 1
        assert json.loads(result.output)[0]["outcome"] == "refused"
        mock_hive.set.assert_not_called()

    def test_a_refused_id_does_not_hide_the_ones_written(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        ext_calls_answers.answers["catalog"] = [
            {"id": "m1", "tag": CAT_TAG, "data": CAT_DATA},
            {"id": "m2", "tag": CAT_TAG, "data": CAT_DATA},
            {"id": "m3", "tag": CAT_TAG, "data": CAT_DATA},
        ]
        ext_calls_answers.answers["catalog_status"] = [
            {"id": "m1", "state": "new"}, {"id": "m2", "state": "edited"}, {"id": "m3", "state": "new"},
        ]
        result = run(["mitigation", "catalog-install", "--id", "m1", "--id", "m2", "--id", "m3"])
        assert result.exit_code == 1
        assert [(r["id"], r["outcome"]) for r in json.loads(result.output)] == [
            ("m1", "installed"), ("m2", "refused"), ("m3", "installed"),
        ]
        assert [c[0][0].name for c in mock_hive.set.call_args_list] == ["m1", "m3"]
        # The catalog and its states are read once for every id.
        actions = [a for a, _ in ext_calls_answers.calls]
        assert actions.count("catalog") == 1 and actions.count("catalog_status") == 1

    def test_a_permission_error_does_not_hide_the_ones_written(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        ext_calls_answers.answers["catalog"] = [
            {"id": "m1", "tag": CAT_TAG, "data": CAT_DATA},
            {"id": "m2", "tag": CAT_TAG, "data": CAT_DATA},
        ]
        ext_calls_answers.answers["catalog_status"] = [
            {"id": "m1", "state": "new"}, {"id": "m2", "state": "new"},
        ]
        mock_hive.set.side_effect = [None, PermissionDeniedError("missing mitigation.draft")]
        result = run(["mitigation", "catalog-install", "--id", "m1", "--id", "m2"])
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert [(r["id"], r["outcome"]) for r in out] == [("m1", "installed"), ("m2", "refused")]
        assert "missing mitigation.draft" in out[1]["error"]

    def test_a_record_deleted_before_the_update_is_not_recreated(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "update_available")
        mock_hive.get.side_effect = ApiError(
            "nope", status_code=400, response_body={"error": "lc_error_code:RECORD_NOT_FOUND - m1"},
        )
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        mock_hive.set.assert_not_called()
        assert json.loads(result.output)[0]["outcome"] == "changed"

    def test_an_update_refused_on_its_etag_is_changed(self, ext_calls_answers, rec_hive):
        _hive_cls, mock_hive = rec_hive
        _catalog(ext_calls_answers, "update_available", "update_available")
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, enabled=True, etag="e1")
        mock_hive.set.side_effect = ApiError("lc_error_code:ETAG_MISMATCH", status_code=409)
        result = run(["mitigation", "catalog-install", "--id", "m1"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)[0]["outcome"] == "changed"


class TestRecordCommands:
    def test_record_group_targets_the_mitigation_hive(self):
        with patch("limacharlie.commands._hive_shortcut.Client"), \
             patch("limacharlie.commands._hive_shortcut.Organization"), \
             patch("limacharlie.commands._hive_shortcut.Hive") as hive_cls:
            rec = MagicMock()
            rec.to_dict.return_value = {"data": {"status": "draft"}, "usr_mtd": {}, "sys_mtd": {}}
            hive_cls.return_value.get.return_value = rec
            result = run(["mitigation", "record", "get", "--key", "m1"])
        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "mitigation"

    def test_activate_changes_only_the_status_conditionally(self, ext, rec_hive):
        _hive_cls, mock_hive = rec_hive
        mock_hive.get.return_value = HiveRecord(
            name="m1", data={"title": "t", "status": "draft"}, enabled=True, tags=["x"], etag="e1",
        )
        result = run(["mitigation", "record", "activate", "--key", "m1"])
        assert result.exit_code == 0, result.output
        record = mock_hive.set.call_args[0][0]
        assert record.data == {"title": "t", "status": "active"} and record.etag == "e1"
        # Data only: the hive keeps the stored metadata untouched.
        assert (record.enabled, record.tags, record.comment, record.expiry) == (None, None, None, None)
        assert json.loads(result.output) == {"id": "m1", "status": "active", "outcome": "changed"}

    def test_a_disabled_record_is_not_activated(self, ext, rec_hive):
        # As in the console: enabling it later would otherwise arm it unnoticed.
        _hive_cls, mock_hive = rec_hive
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, enabled=False, etag="e1")
        result = run(["mitigation", "record", "activate", "--key", "m1"])
        assert result.exit_code == 1
        mock_hive.set.assert_not_called()
        out = json.loads(result.output)
        assert out["outcome"] == "disabled" and "enable" in out["warning"]

    def test_an_active_disabled_record_is_reported_disabled(self, ext, rec_hive):
        _hive_cls, mock_hive = rec_hive
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "active"}, enabled=False, etag="e1")
        result = run(["mitigation", "record", "deactivate", "--key", "m1"])
        assert result.exit_code == 0, result.output
        assert mock_hive.set.call_args[0][0].data == {"status": "draft"}

        mock_hive.set.reset_mock()
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, enabled=False, etag="e2")
        result = run(["mitigation", "record", "deactivate", "--key", "m1"])
        assert result.exit_code == 0, result.output
        mock_hive.set.assert_not_called()
        out = json.loads(result.output)
        assert out["outcome"] == "unchanged" and "disabled" in out["warning"]

    def test_deactivate_and_no_op(self, ext, rec_hive):
        _hive_cls, mock_hive = rec_hive
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "active"}, etag="e1")
        result = run(["mitigation", "record", "deactivate", "--key", "m1"])
        assert result.exit_code == 0, result.output
        assert mock_hive.set.call_args[0][0].data == {"status": "draft"}

        mock_hive.set.reset_mock()
        mock_hive.get.return_value = HiveRecord(name="m1", data={"status": "draft"}, etag="e2")
        result = run(["mitigation", "record", "deactivate", "--key", "m1"])
        assert result.exit_code == 0, result.output
        mock_hive.set.assert_not_called()
        assert json.loads(result.output)["outcome"] == "unchanged"

    def test_record_explain_texts(self):
        for path in ("record", "record.set", "record.activate", "record.deactivate", "record.list",
                     "catalog-install"):
            assert get_explain(f"mitigation.{path}"), path
