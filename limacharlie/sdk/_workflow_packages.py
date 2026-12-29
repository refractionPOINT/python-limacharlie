"""Exact, bounded transfers of immutable workflow assets."""

from __future__ import annotations

import base64
import random
import time
from pathlib import Path
from typing import Any, Callable

from ..workflow.contract import LIMITS, binary, canonical, loads, sha256, validate
from ..workflow.project import _source, unpack
from ..workflow.source import _inventory, _package_id
from ._workflow_http import WorkflowsError, _put, _upload_expired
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


# The states of a run that has ended.
RUN_ENDED = ("completed", "failed", "blocked", "partial", "timed_out", "cancelled")

# A poll is one small read: rather ask again than wait long for a lost answer.
_POLL_SECONDS = 15
# All commands of a caller in an organization share one hourly limit for reads, so a build is
# polled less often the longer it takes: the pause is a tenth of the time so far.
_MIN_PAUSE_SECONDS = 1
_MAX_PAUSE_SECONDS = 15
_PAUSE_PART = 0.1
# The last poll is so long before the end, to see a build that ended during a long pause.
_LAST_POLL_SECONDS = 2


def _poll_pause(waited: float, failures: int, asked: float) -> float:
    """The seconds until the next poll

    ``failures`` is the number of polls in a row that failed, and ``asked`` the
    pause that the service wants. Commands that began together spread out.
    """
    pause = min(max(_MIN_PAUSE_SECONDS, waited * _PAUSE_PART), _MAX_PAUSE_SECONDS)
    if failures:
        pause = max(pause, min(2 ** (failures - 1), _MAX_PAUSE_SECONDS), asked)
    return pause * random.uniform(1, 1.25)


def _passing(error: WorkflowsError) -> bool:
    """Whether a read that failed like this may succeed when it is repeated"""
    status = error.status_code or 0
    return error.error_code == "unavailable" or status in (408, 429) or status >= 500


def _poll(read, known, seconds, ended, *, on_poll=None):
    """Repeat a read until what it gives has ended, or the time is up

    A failed read says nothing about the thing itself, so it is repeated with
    backoff until the time is up. An answer without a state is read at once.

    Args:
        read: Reads it once, with the seconds that this may take.
        known: What the caller knows so far.
        seconds: How long to go on. Zero takes any state for the end.
        ended: Whether an answer is the last one.
        on_poll: Gets the last answer before each pause.

    Returns:
        The last answer, and what the caller says when the wait ended first: a
        ``reason`` of ``wait_timeout``, ``unavailable`` when the last reads got no
        answer, or ``limit_reached`` when the service refused them because of too
        many requests, with its sentence in ``message``. None when it has ended.
    """
    began = time.monotonic()
    deadline = began + seconds
    late = {"reason": "wait_timeout"}
    failures, asked = 0, 0.0
    while True:
        # Any state that is no end, also one that this version does not know, may still change.
        if "state" in known and (ended(known) or not seconds):
            return known, None
        # The very first read is made at once and has its full time, so that a short wait shows a state.
        first = "state" not in known and not failures
        now = time.monotonic()
        remaining = deadline - now
        if not first and remaining > 0:
            if on_poll is not None:
                on_poll(known)
            pause = _poll_pause(now - began, failures, asked)
            if remaining > _LAST_POLL_SECONDS and not asked:
                pause = min(pause, remaining - _LAST_POLL_SECONDS)
            time.sleep(min(pause, remaining))
            remaining = deadline - time.monotonic()
        if remaining <= 0:
            return known, late
        timeout = _POLL_SECONDS if first else min(_POLL_SECONDS, remaining)
        try:
            known = read(timeout)
            late = {"reason": "wait_timeout"}
            failures, asked = 0, 0.0
        except WorkflowsError as exc:
            if not _passing(exc):
                raise
            if exc.status_code == 429:
                # This is an answer. It says which limit is reached, and nothing about the thing itself.
                late = {"reason": "limit_reached", "message": exc.message or "the limit for requests of this kind is reached"}
            # A poll that the end of the wait cut short says nothing about the service.
            elif timeout == _POLL_SECONDS or exc.status_code is not None or time.monotonic() < deadline:
                late = {"reason": "unavailable"}
            failures += 1
            asked = (exc.retry_after_ms or 0) / 1000


def _wait(service, receipt, seconds, expected=None, *, package_id=None, on_poll=None):
    """Poll a build until it ends or the time is up

    Only this read is repeated: never the request that started the build.
    """
    build_id = receipt.get("build_id")

    def read(timeout):
        try:
            return service._invoke("get_build", {"build_id": build_id}, timeout=timeout)
        except WorkflowsError as exc:
            if not _passing(exc):
                exc.build_id = build_id
            raise

    def ended(build):
        nonlocal package_id
        if package_id and build.get("package_sha256") != package_id:
            raise WorkflowsError("unexpected_package")
        package_id = package_id or build.get("package_sha256")
        if build["state"] == "completed":
            artifact = build.get("artifact_sha256")
            if not artifact or (expected and artifact != expected):
                raise WorkflowsError("unexpected_artifact")
        return build["state"] in ("completed", "failed", "cancelled")

    build, late = _poll(read, receipt, seconds, ended, on_poll=on_poll)
    if late is not None:
        return {**build, "ok": False, **late}
    return {**build, "ok": False} if build["state"] in ("failed", "cancelled") else build


def _wait_run(service, run_id, seconds, *, on_poll=None):
    """Poll a run until it ends or the time is up: what is known of it, and why the wait ended first

    A run that waits has not ended, also when it waits for a person: that is why it is read on.
    """
    return _poll(
        lambda timeout: service._invoke("get_run", {"run_id": run_id}, timeout=timeout), {"run_id": run_id}, seconds,
        lambda run: "ended_ms" in run or run["state"] in RUN_ENDED, on_poll=on_poll,
    )


# How long a publication asks again while the service has no room for it. A place is free when
# another build ends, which can take minutes. An upload and its key are good for 15 minutes.
_ROOM_SECONDS = 12 * 60
_MIN_ROOM_SECONDS = 2 * 60
_MAX_ROOM_PAUSE_SECONDS = 10


def _no_room(error: WorkflowsError) -> bool:
    """Whether the service took nothing, and may take the same request a little later"""
    busy = error.error_code == "unavailable" and error.reason_code == "CAPACITY_BUSY" and error.retryable
    return busy or (error.status_code == 429 and bool(error.retry_after_ms))


class _Room:
    """Send a request again, with its key, while the service has no room for it

    ``on_busy`` is called once, before the first pause. ``paused`` is the time
    spent in pauses.
    """

    def __init__(self, wait: int, on_busy: Callable[[], None] | None):
        self.until = time.monotonic() + (max(_MIN_ROOM_SECONDS, min(wait, _ROOM_SECONDS)) if wait else _ROOM_SECONDS)
        self.on_busy = on_busy
        self.paused = 0.0

    def ask(self, request: Callable[[], Any], expires_at_ms: int | None = None) -> Any:
        """``expires_at_ms`` is the end of the upload that the request is about"""
        least = 1
        while True:
            try:
                return request()
            except WorkflowsError as exc:
                if not _no_room(exc):
                    raise
                # Many publications that begin together must not ask together again.
                pause = max(least, (exc.retry_after_ms or 0) / 1000) * random.uniform(1, 1.5)
                left = None if expires_at_ms is None else expires_at_ms / 1000 - time.time()
                if time.monotonic() + pause > self.until:
                    exc.hint = _publish_later(left, pause)
                    raise
                if left is not None and left <= pause:
                    raise _upload_expired() from None
            least = min(least * 2, _MAX_ROOM_PAUSE_SECONDS)
            if self.on_busy is not None and not self.paused:
                self.on_busy()
            time.sleep(pause)
            self.paused += pause


def _publish_later(left: float | None, pause: float) -> str:
    """What to do when there was no room all the time

    ``left`` is how long the upload is still good, and ``pause`` how long the service wants to be left alone.
    """
    if left is None:
        return "Nothing was uploaded. Publish again later."
    minutes = int(left // 60)
    if minutes < 1 or left <= pause:
        return "Publish again later, with a new idempotency key."
    return (
        f"Publish again with the same idempotency key in the next {minutes} minute{'s' if minutes > 1 else ''}, "
        "or later with a new one."
    )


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
        on_busy: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Upload a locked project once and wait for verification and grant delivery.

        Requires workflow.get and workflow.set here and workflow.set in each target.
        Publication leaves Hive records untouched.

        While the service has no room for another build, or says when to come back
        after too many requests, the same request is sent again until ``wait`` is
        over, for at least 2 and at most 12 minutes, and for 12 minutes when ``wait``
        is zero. The time to send the files does not count. To publish many projects,
        publish at most 8 at the same time.

        Args:
            directory: Locked project root.
            idempotency_key: Stable key for this exact project and target selection.
                It is good for 15 minutes from the upload. After that, use a new one.
            targets: Up to 2048 distinct same-region recipients. Omit for this organization
                alone. An explicit list grants access only to the listed organizations.
            wheels_dir: Local directory with the locked wheels.
            wait: Seconds to wait for room and verification, or zero to return the
                receipt.
            on_poll: Called with the last known build before each pause, to show
                that the build still runs.
            on_busy: Called once when the service cannot take the request yet and
                it is going to be sent again.

        Returns:
            dict: Build with build_id and package_sha256. ok=False when the build
                failed, or when the wait ended first: then reason is
                "wait_timeout", "unavailable" when the last polls got no answer,
                or "limit_reached" when the service refused them because of too
                many requests, with its sentence in message. The build goes on:
                do not publish again, poll its build_id with get_build.

        Raises:
            ValueError: Invalid project, target list or wait duration.
            WorkflowsError: Refusal, unexpected digest or uncertain upload or build outcome.
                When there was no room all the time, ``hint`` says how to publish again.
        """
        _require(type(wait) is int and 0 <= wait <= 3600, "invalid wait duration")
        files, data, build, package_id = _upload_data(directory, wheels_dir)
        room = _Room(wait, on_busy)
        upload = room.ask(lambda: self.create_upload(files=files, targets=targets, idempotency_key=idempotency_key))
        expires = upload["expires_at_ms"]
        began = time.monotonic()
        for slot in upload["slots"]:
            _put(slot["url"], data[slot["sha256"]], expires)
        # Sending the files is no wait for room.
        room.until += time.monotonic() - began
        if expires <= time.time() * 1000:
            raise _upload_expired()
        key = _compile_key(idempotency_key)
        receipt = room.ask(
            lambda: self.compile_project(**build, upload_id=upload["upload_id"], idempotency_key=key), expires
        )
        # At least one more second, so that the answer names the build.
        rest = max(wait - room.paused, 1) if wait else 0
        return _wait(self, receipt, rest, package_id=package_id, on_poll=on_poll)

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
