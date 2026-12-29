"""Render compiler and tool diagnostics like a compiler does.

``flow.py:12:9: error[await_required]: w.collect must be awaited``, then the
source line and a caret under the span. Spans carry byte offsets into the
exact file the compiler read; the renderer converts them to a 1-based line and
character column using the file it holds, and checks the file's digest so a
stale span is never drawn under the wrong text.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

from ..output import format_line_for_reading
from .contract import sha256

# Advice for the diagnostics that carry no hint of their own. The compiler
# writes its own hint for everything it refuses to lower.
HINTS = {
    "syntax_error": "This is not valid Python; fix the marked line.",
    "invalid_suite": "Check the suite against `limacharlie workflow schema Suite`: every step a case reaches needs its "
    "observation, in time order, and every observation is used.",
    "suite_version": 'Suites are format "limacharlie.workflow-tests" version 3.',
    "missing_evidence": "A step has no recorded answer: add its observation to the case, or its fake to the test.",
    "isolated_runtime_unavailable": "Run activities with `limacharlie workflow test` (pytest) or the regional build.",
}

# The compiler only says that a field of the observation is wrong or missing. Its form is not that of an event.
_SIGNAL = re.compile(r"\bthe signal observation of step .* has a wrong or missing field\.\Z", re.S)
_SIGNAL_HINT = (
    "Write the answer to a signal at its step, with its name as `op` and `key`, and the answer in `result`: "
    '{"kind": "signal", "at": {"step_id": "<step>", "path": [], "attempt": 1}, "offset_ms": 0, "op": "<name>", '
    '"key": "<name>", "result": {"status": "ok", "value": {...}}}. When nobody answers: '
    '"result": {"status": "timed_out", "code": "deadline"}.'
)


def explain(diagnostic: Mapping[str, Any]) -> dict[str, Any]:
    """The diagnostic, with a hint that shows the correct form where the compiler's own hint does not"""
    if diagnostic.get("code") == "invalid_suite" and _SIGNAL.search(diagnostic.get("message", "")):
        return {**diagnostic, "hint": _SIGNAL_HINT}
    return dict(diagnostic)


def _location(data: bytes, start: int, end: int) -> tuple[int, int, str, int]:
    start = max(0, min(start, len(data)))
    end = max(start, min(end, len(data)))
    line_start = data.rfind(b"\n", 0, start) + 1
    line_end = data.find(b"\n", start)
    if line_end < 0:
        line_end = len(data)
    if data[line_start:line_end].endswith(b"\r"):
        line_end -= 1  # The end of a line in a file from Windows.
    line_no = data.count(b"\n", 0, start) + 1
    text = data[line_start:line_end].decode("utf-8", "replace")
    column = len(data[line_start:start].decode("utf-8", "replace")) + 1
    width = len(data[start : min(end, line_end)].decode("utf-8", "replace"))
    return line_no, column, text, max(1, width)


def render_one(diagnostic: Mapping[str, Any], files: Mapping[str, bytes] | None = None) -> str:
    """Render one diagnostic as text"""
    severity = diagnostic.get("severity", "error")
    code = diagnostic.get("code", "invalid")
    message = diagnostic.get("message", "")
    hint = diagnostic.get("hint") or HINTS.get(code)
    span = diagnostic.get("span")
    where = ""
    lines: list[str] = []
    if span:
        path = span["path"]
        data = (files or {}).get(path)
        if data is not None and sha256(data) == span.get("file_sha256", sha256(data)):
            line_no, column, text, width = _location(data, span["start_byte"], span["end_byte"])
            where = f"{path}:{line_no}:{column}: "
            gutter = len(str(line_no))
            lines.append(f"{' ' * gutter} |")
            lines.append(f"{line_no} | {text}")
            lines.append(f"{' ' * gutter} | {' ' * (column - 1)}{'^' * width}")
        else:
            where = f"{path}:byte {span['start_byte']}: "
    elif diagnostic.get("step_id"):
        where = f"step {diagnostic['step_id']}: "
    elif diagnostic.get("pointer"):
        where = f"{diagnostic['pointer']}: "
    out = [f"{where}{severity}[{code}]: {message}", *lines]
    if hint:
        out.append(f"  = hint: {hint}")
    # A build of the service can say what somebody else wrote: no line of it moves the cursor or adds a line.
    return "\n".join(format_line_for_reading(line) for line in out)


def render(diagnostics: list[Mapping[str, Any]], root: str | Path | Mapping[str, bytes] | None = None) -> str:
    """Render diagnostics, reading span files from a project root or a files map"""
    files: dict[str, bytes] = {}
    if isinstance(root, Mapping):
        files = dict(root)
    elif root is not None:
        base = Path(root).resolve()
        for d in diagnostics:
            span = d.get("span")
            if span and span["path"] not in files:
                candidate = (base / span["path"]).resolve()
                if candidate.is_relative_to(base) and candidate.is_file():
                    files[span["path"]] = candidate.read_bytes()
    return "\n".join(render_one(d, files) for d in diagnostics)
