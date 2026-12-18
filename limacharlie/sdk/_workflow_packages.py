"""Exact, bounded transfers of immutable workflow assets."""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, Callable
from ..workflow import models as m

from ..workflow.contract import LIMITS, binary, canonical, loads, sha256, validate
from ..workflow.files import wheels
from ..workflow.project import _source, unpack
from ._workflow_http import WorkflowsError, _put
from ._workflow_routes import WorkflowRoutes
from ._workflow_wire import _require


def _assemble(fetch: Callable, *, digest=None, size=None, export=None, limit=16 << 20):
    raw = bytearray()
    # A malicious responder cannot stretch a download into millions of tiny calls.
    for _ in range(1 + limit // LIMITS["chunk_bytes"]):
        chunk = fetch(len(raw))
        if export is not None:
            _require(all(chunk[k] == export[k] for k in ("export_id", "evidence_id", "expires_at_ms")))
        if digest is None:
            digest, size = chunk["sha256"], chunk["size"]
        _require(
            chunk["sha256"] == digest
            and chunk["size"] == size
            and size <= limit
            and chunk["offset"] == len(raw)
        )
        raw.extend(binary(chunk["data"]))
        if chunk["eof"]:
            _require(len(raw) == size and sha256(bytes(raw)) == digest)
            if export is not None:
                _require(export["expires_at_ms"] > time.time() * 1000)
            return bytes(raw)
    raise ValueError("too many object chunks")


def _upload_data(bundle, wheels_dir):
    data, lock, tree = unpack(bundle)
    m = bundle["manifest"]
    paths = _source(m)
    project = paths["workflow.toml"]
    files = []
    build = {"runtime_id": m["runtime"]["id"]}

    def add(kind, raw):
        key = sha256(raw)
        data[key] = raw
        files.append({"kind": kind, "sha256": key, "size": len(raw)})
        return key

    for blob in paths.values():
        add("source", data[blob["sha256"]])
    build["project_sha256"] = add("project", data[project["sha256"]])
    build["source_tree_sha256"] = add("tree", tree)
    for name in ("lock", "plan", "source_map", "suite"):
        build[name + "_sha256"] = add(name, data[m[name]["sha256"]])
    pylock = data[lock["pylock"]["sha256"]]
    add("pylock", pylock)
    for raw in wheels(pylock, data[paths["pyproject.toml"]["sha256"]], lock["target"], wheels_dir).values():
        add("wheel", raw)
    return files, data, build


class Packages(WorkflowRoutes):
    """Stage packages and retrieve private content through scoped gateway requests"""

    def publish_package(self, bundle: dict, *, idempotency_key: str, wheels: Path | None = None) -> m.Build:
        """Submit a verified inventory for a hosted build with workflow.set.

        Args:
            bundle: Unmodified local workflow-tool bundle.
            idempotency_key: Stable publication key, scoped by operation.
            wheels: Offline store for the selected dependency closure.

        Returns:
            dict: Accepted build with build_id. Check completion and artifact digest before use.

        Raises:
            ValueError: Invalid package, wheel selection or upload configuration.
            WorkflowsError: Refusal or uncertain PUT or build outcome. No retries.
        """
        files, data, build = _upload_data(bundle, wheels)
        upload = self.create_upload(files=files, idempotency_key=idempotency_key)
        for slot in upload["slots"]:
            _put(slot["url"], data[slot["sha256"]], upload["expires_at_ms"])
        if upload["expires_at_ms"] <= time.time() * 1000:
            raise WorkflowsError("upload_expired")
        result = self.create_build(**build, upload_id=upload["upload_id"], idempotency_key=idempotency_key)
        if "artifact_sha256" in result and result["artifact_sha256"] != sha256(canonical(bundle["manifest"])):
            raise WorkflowsError("unexpected_artifact")
        return result

    def download_package(self, artifact_sha256: str) -> dict[str, Any]:
        """Read and verify the complete source bundle with workflow.get.

        Args:
            artifact_sha256: Exact artifact to retrieve.

        Returns:
            dict: Canonicalizable Bundle with every referenced blob.

        Raises:
            ValueError: Mismatched inventory, size, offset or hash.
            WorkflowsError: A read failed or was denied.
        """
        manifest = self.get_package(artifact_sha256=artifact_sha256)["manifest"]
        paths = _source(manifest)
        data = {}
        total = 0

        def get(blob):
            nonlocal total
            key = blob["sha256"]
            if key not in data:
                total += blob["size"]
                _require(total <= 40 << 20 and blob["size"] <= 16 << 20)
                data[key] = _assemble(
                    lambda offset: self.get_blob(artifact_sha256=artifact_sha256, sha256=key, offset=offset),
                    digest=key,
                    size=blob["size"],
                )
            _require(len(data[key]) == blob["size"])
            return data[key]

        for ref in paths.values():
            get(ref)
        lock = loads(get(manifest["lock"]))
        validate("Lock", lock)
        get(lock["pylock"])
        for key in ("plan", "suite", "source_map"):
            get(manifest[key])
        for activity in manifest["activities"].values():
            _require(activity["code"]["sha256"] == sha256(canonical(manifest["source"])))
            get(activity["code"])
        bundle = {"manifest": manifest, "blobs": {k: base64.b64encode(v).decode() for k, v in data.items()}}
        unpack(bundle)
        return bundle

    def download_evidence(self, export_id: str) -> bytes:
        """Retrieve a private export with workflow.evidence.get and workflow.evidence.export.

        Args:
            export_id: Authorized ready export.

        Returns:
            bytes: Exact export, including its completeness marker.

        Raises:
            ValueError: Export is pending, expired or internally inconsistent.
            WorkflowsError: Authorization or download failed.
        """
        export = self.get_export(export_id=export_id)
        _require(export["state"] == "ready", "export is not ready")
        return _assemble(lambda offset: self.read_export(export_id=export_id, offset=offset), export=export)
