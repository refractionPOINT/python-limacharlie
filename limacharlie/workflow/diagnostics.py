"""Render compiler and tool diagnostics like a compiler does.

``flow.py:12:9: error[await_required]: w.collect must be awaited``, then the
source line and a caret under the span. Spans carry byte offsets into the
exact file the compiler read; the renderer converts them to a 1-based line and
character column using the file it holds, and checks the file's digest so a
stale span is never drawn under the wrong text.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .contract import sha256

# Specific guidance per compiler code, shown when the diagnostic has no hint.
HINTS = {
    "await_required": "Flow operations are async: write `x = await w.collect(...)`.",
    "unsupported_syntax": "Use named Flow operations. Move general Python logic to an activity.",
    "invalid_retry": 'Use retry={"max_attempts": N, "backoff_s": B, "on": ["lost", "exception"]}; reads take no "on".',
    "invalid_step": "Every Flow call needs a unique literal step ID as its first argument.",
    "duplicate_step": "Step IDs must be unique across the whole flow.",
    "invalid_project": "Check workflow.toml: only the documented keys are allowed.",
    "suite_version": 'Suites are format "limacharlie.workflow-tests" version 3.',
    "isolated_runtime_unavailable": "Run activities with `limacharlie workflow test` (pytest) or the regional build.",
    "literal_required": "Step IDs, aliases, operations, table names and subscript keys must be literal strings.",
    "flow_rebinding": "Do not assign to the Flow parameter.",
    "branch_rebinding_unsupported": "Bind a new name inside a branch; a name bound before the `if` cannot be reassigned in it.",
    "branch_return_unsupported": "Return after the `if`, not inside a branch body.",
    "return_after_branch_required": "At least one branch must fall through to code after the `if`.",
    "unreachable": "Nothing may follow a `return`.",
    "missing_return": "End the workflow function with `return <value>`.",
    "invalid_group": "`fn=` must name another async function in this module (no recursion).",
    "plan_limit": "A plan has at most 512 steps and 8 nested scopes; move work into activities or subflows.",
    "activity_abi": "An activity entry is a plain `def NAME(ctx, inputs)` with no defaults or decorators.",
    "undeclared_read": "`ctx.read` needs a literal alias listed in the activity's `reads` and a `key=` argument.",
    "unexpected_file": "Add the file to `include` in workflow.toml, or move it out of the project.",
    "invalid_pylock": "pylock.toml must be lock-version 1.0 with at most 128 packages.",
    "invalid_wheel": "Each pylock package needs exactly one wheel with name, size and sha256, sorted by name.",
    "compiler_runtime_mismatch": "Reinstall the toolchain with a CPython 3.13 interpreter (`workflow tool install`).",
    "syntax_error": "This is not valid Python; fix the marked line.",
}


def _location(data: bytes, start: int, end: int) -> tuple[int, int, str, int]:
    start = max(0, min(start, len(data)))
    end = max(start, min(end, len(data)))
    line_start = data.rfind(b"\n", 0, start) + 1
    line_end = data.find(b"\n", start)
    if line_end < 0:
        line_end = len(data)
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
    hint = diagnostic.get("hint")
    specific = HINTS.get(code)
    # The pinned compiler gives every lowering error the generic hint; prefer
    # the code's own advice when there is one.
    if specific and (not hint or (hint == HINTS["unsupported_syntax"] and code != "unsupported_syntax")):
        hint = specific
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
    return "\n".join(out)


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
