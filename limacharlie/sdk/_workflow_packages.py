"""Exact, bounded transfers of immutable workflow assets."""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, Callable

from ..workflow.contract import LIMITS, binary, canonical, loads, sha256, validate
from ..workflow.project import _source, unpack
from ..workflow.source import _inventory, _package_id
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


def _upload_data(directory, wheels_dir):
    doc, entries, data = _inventory(directory, wheels_dir)
    package_id = _package_id(entries)
    files, source = [], []
    build = {"runtime_id": doc["runtime"]}
    for entry in entries:
        role = entry["role"]
        blob = {"sha256": entry["sha256"], "size": entry["size"]}
        files.append({"kind": role, **blob})
        if role == "source":
            source.append({"path": entry["path"], "blob": {**blob, "media_type": "text/plain"}})
        elif role in ("project", "lock", "suite"):
            build[role + "_sha256"] = entry["sha256"]
    # collect() orders paths by UTF-8. The derived tree is uploaded but is
    # not itself a source input to the portable digest.
    tree = canonical(source)
    key = sha256(tree)
    data[key] = tree
    files.append({"kind": "tree", "sha256": key, "size": len(tree)})
    build["source_tree_sha256"] = key
    return files, data, build, package_id


# A poll is one small read: rather ask again than wait long for a lost answer.
_POLL_SECONDS = 15
_MAX_PAUSE_SECONDS = 15


def _passing(error: WorkflowsError) -> bool:
    """Whether a read that failed like this may succeed when it is repeated"""
    status = error.status_code or 0
    return error.error_code == "unavailable" or status in (408, 429) or status >= 500


def _wait(service, receipt, seconds, expected=None, *, package_id=None, on_poll=None):
    """Poll a build until it ends or the time is up

    A failed poll says nothing about the build, so it is repeated with backoff
    until the time is up. Only this read is: never the request that started the
    build. A receipt without a state, only a ``build_id``, is polled at once.
    ``on_poll`` gets the last known receipt before each pause.
    """
    deadline = time.monotonic() + seconds
    reason, failures, pause = "wait_timeout", 0, 0.0
    while True:
        if "state" in receipt:
            if package_id and receipt.get("package_sha256") != package_id:
                raise WorkflowsError("unexpected_package")
            package_id = package_id or receipt.get("package_sha256")
            state = receipt["state"]
            if state == "completed":
                artifact = receipt.get("artifact_sha256")
                if not artifact or (expected and artifact != expected):
                    raise WorkflowsError("unexpected_artifact")
                return receipt
            if state in {"failed", "cancelled"}:
                return {**receipt, "ok": False}
            # Any other state, also one that this version does not know, may still change.
            if not seconds:
                return receipt
            pause = pause or 1
        remaining = deadline - time.monotonic()
        if pause and remaining > 0:
            if on_poll is not None:
                on_poll(receipt)
            time.sleep(min(pause, remaining))
            remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {**receipt, "ok": False, "reason": reason}
        # The very first read has its full time, so that a short wait shows a state.
        first = "state" not in receipt and not failures
        timeout = _POLL_SECONDS if first else min(_POLL_SECONDS, remaining)
        try:
            receipt = service._invoke("get_build", {"build_id": receipt["build_id"]}, timeout=timeout)
            reason, failures, pause = "wait_timeout", 0, 0.0
        except WorkflowsError as exc:
            if not _passing(exc):
                exc.build_id = receipt["build_id"]
                raise
            # A poll that the end of the wait cut short says nothing about the service.
            if timeout == _POLL_SECONDS or exc.status_code is not None or time.monotonic() < deadline:
                reason = "unavailable"
            failures += 1
            pause = max(min(2 ** (failures - 1), _MAX_PAUSE_SECONDS), (exc.retry_after_ms or 0) / 1000)


def _compile_key(idempotency_key: str) -> str:
    """Derive the compile request's key from the publication key, as the Go SDK does."""
    return sha256(b"compile/" + idempotency_key.encode())


class Packages(WorkflowRoutes):
    """Publish projects and retrieve private content through scoped gateway requests"""

    def publish(
        self,
        directory: str | Path,
        *,
        idempotency_key: str,
        targets: list[str] | None = None,
        wheels_dir: str | Path | None = None,
        wait: int = 600,
        on_poll: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Upload a locked project once and wait for verification and grant delivery.

        Requires workflow.get and workflow.set here and workflow.set in each target.
        Publication leaves Hive records untouched.

        Args:
            directory: Locked project root.
            idempotency_key: Stable key for this exact project and target selection.
            targets: Up to 2048 distinct same-region recipients. Omit for this organization
                alone. An explicit list grants access only to the listed organizations.
            wheels_dir: Local directory with the locked wheels.
            wait: Seconds to poll for verification, or zero to return the receipt.
            on_poll: Called with the last known build before each pause, to show
                that the build still runs.

        Returns:
            dict: Build with build_id and package_sha256. ok=False when the build
                failed, or when the wait ended first: then reason is
                "wait_timeout", or "unavailable" when the last polls got no
                answer. The build goes on, so poll its build_id with get_build.

        Raises:
            ValueError: Invalid project, target list or wait duration.
            WorkflowsError: Refusal, unexpected digest or uncertain upload or build outcome.
        """
        _require(type(wait) is int and 0 <= wait <= 3600, "invalid wait duration")
        files, data, build, package_id = _upload_data(directory, wheels_dir)
        upload = self.create_upload(files=files, targets=targets, idempotency_key=idempotency_key)
        for slot in upload["slots"]:
            _put(slot["url"], data[slot["sha256"]], upload["expires_at_ms"])
        if upload["expires_at_ms"] <= time.time() * 1000:
            raise WorkflowsError("upload_expired")
        receipt = self.compile_project(
            **build, upload_id=upload["upload_id"], idempotency_key=_compile_key(idempotency_key)
        )
        return _wait(self, receipt, wait, package_id=package_id, on_poll=on_poll)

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
