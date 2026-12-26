"""Streaming + interactive runtime for `limacharlie ai session attach`.

Kept in its own module so the main ``commands/ai.py`` file stays readable.
Exposes :func:`run_attach` which is called by the Click command and
handles both the passive "view the stream" and the interactive
"chat with the session" modes.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import sys
import threading
from typing import Any

import click

from ..sdk.ai import AI as AISDK
from ..sdk.ai_session import (
    AttachmentForbidden,
    MSG_ASK_USER_QUESTION,
    MSG_ASSISTANT,
    MSG_ERROR,
    MSG_HISTORY,
    MSG_RESULT,
    MSG_SESSION_END,
    MSG_SYSTEM,
    MSG_TOOL_APPROVAL_REQUEST,
    MSG_TOOL_RESULT,
    MSG_TOOL_USE,
    MSG_USER,
    SessionAttachment,
)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_attach(sdk: AISDK, session_id: str, *,
               read_only: bool,
               interactive: bool,
               show_history: bool,
               raw: bool,
               verbose: bool = False,
               initial_prompt: str | None = None) -> int:
    """Run the attach session loop.

    ``initial_prompt`` is sent as the first message after the WebSocket
    connects.  Used by ``ai chat`` to seed a new session; attach leaves
    it ``None``.

    ``verbose`` disables the default noise filter (plumbing system
    subtypes, empty assistant/user/result frames, session_status pings)
    and also prints full ISO timestamps instead of HH:MM:SS.

    Returns the process exit code: 0 on clean disconnect, 1 on error.
    """
    try:
        return asyncio.run(_attach(
            sdk, session_id,
            read_only=read_only,
            interactive=interactive,
            show_history=show_history,
            raw=raw,
            verbose=verbose,
            initial_prompt=initial_prompt,
        ))
    except KeyboardInterrupt:
        return 0


# ---------------------------------------------------------------------------
# Async core
# ---------------------------------------------------------------------------

async def _attach(sdk: AISDK, session_id: str, *,
                  read_only: bool,
                  interactive: bool,
                  show_history: bool,
                  raw: bool,
                  verbose: bool = False,
                  initial_prompt: str | None = None) -> int:
    # Choose the endpoint.  If the user didn't force --read-only and the
    # owner endpoint refuses us with 403, fall back transparently.
    att = sdk.attach_session(session_id, read_only=read_only)
    try:
        await att.connect()
    except AttachmentForbidden:
        if read_only:
            _err("Access denied: you do not have ai_agent.get on this org.")
            return 1
        _notice("Owner access denied; retrying in read-only mode.")
        att = sdk.attach_session(session_id, read_only=True)
        try:
            await att.connect()
        except AttachmentForbidden:
            _err("Access denied for both owner and org-scoped endpoints.")
            return 1
        read_only = True

    _notice(
        f"Attached to session {session_id} "
        f"({'read-only' if read_only else 'interactive'} mode). "
        f"Ctrl+C to detach."
    )

    try:
        async with att:
            if initial_prompt and not read_only:
                try:
                    await att.send_prompt(initial_prompt)
                except Exception as e:
                    _err(f"failed to send initial prompt: {e}")
                    return 1

            console = _Console() if interactive and not read_only else None
            reader = asyncio.create_task(_reader_loop(
                att,
                console=console,
                show_history=show_history,
                raw=raw,
                verbose=verbose,
            ))
            tasks = [reader]
            try:
                if console is not None:
                    console.start()
                    writer = asyncio.create_task(_input_loop(att, console))
                    tasks.append(writer)
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    if not reader.done() and writer.result():
                        _notice("Detached.")
                        return 0
                    # The input ended without /quit (piped stdin): keep
                    # showing the stream until the session ends.
                await reader
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except _InputClosed:
        _err("The agent is waiting for an answer, but the input is closed. "
             "Attach again to answer it.")
        return 1
    except Exception as e:
        _err(f"Connection error: {e}")
        return 1

    return 0


# ---------------------------------------------------------------------------
# Reader (server -> terminal)
# ---------------------------------------------------------------------------

async def _reader_loop(att: SessionAttachment, *,
                       console: _Console | None,
                       show_history: bool,
                       raw: bool,
                       verbose: bool = False) -> None:
    async for msg in att.messages():
        if raw:
            click.echo(json.dumps(msg))
            if msg.get("type") == MSG_SESSION_END:
                return
            continue

        mtype = msg.get("type")
        payload = msg.get("payload") or {}

        if mtype == MSG_HISTORY:
            if show_history:
                messages = payload.get("messages") or []
                _print_banner(f"History ({len(messages)} messages)")
                for m in messages:
                    if _should_skip_message(m, verbose):
                        continue
                    _render_message(m, verbose=verbose)
                _print_banner("Live stream")
            continue

        if mtype == MSG_TOOL_APPROVAL_REQUEST and console is not None:
            await _handle_approval(att, payload, console)
            continue

        if mtype == MSG_ASK_USER_QUESTION and console is not None:
            await _handle_question(att, payload, console)
            continue

        if not _should_skip_message(msg, verbose):
            _render_message(msg, verbose=verbose)

        if mtype == MSG_SESSION_END:
            return


# ---------------------------------------------------------------------------
# Writer (terminal -> server)
# ---------------------------------------------------------------------------

class _InputClosed(Exception):
    """An answer is needed from the user, but stdin has reached its end."""


class _Console:
    """The only reader of stdin while a session is attached.

    A line typed by the user is either a prompt for the agent or the answer to
    an approval or a question.  Two readers of stdin would each get some of the
    lines, so everything goes through here, and :func:`_input_loop` hands a line
    to the pending question when there is one.

    The lines are read in a daemon thread: a blocked read cannot be cancelled,
    and must not keep the process alive after ``/quit`` or the session's end.
    """

    def __init__(self) -> None:
        self._lines: asyncio.Queue[str | None] = asyncio.Queue()
        self._question: asyncio.Future[str | None] | None = None
        self._closed = False

    def start(self) -> None:
        threading.Thread(
            target=self._read, args=(asyncio.get_running_loop(),),
            name="lc-attach-stdin", daemon=True,
        ).start()

    def _read(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            while True:
                try:
                    line = sys.stdin.readline()
                except (OSError, ValueError):
                    line = ""
                loop.call_soon_threadsafe(
                    self._lines.put_nowait, line.rstrip("\r\n") if line else None)
                if not line:
                    return
        except RuntimeError:  # the event loop is gone: we have detached
            return

    async def next_line(self) -> str | None:
        """The next line, or ``None`` at the end of the input."""
        return await self._lines.get()

    async def ask(self, prompt: str) -> str | None:
        """Show ``prompt`` and wait for the user's next line.

        Returns ``None`` when the user interrupted the agent instead of
        answering.  Raises :class:`_InputClosed` when no answer can come.
        """
        if self._closed:
            raise _InputClosed()
        click.echo(f"{prompt}: ", nl=False)
        self._question = asyncio.get_running_loop().create_future()
        try:
            return await self._question
        finally:
            self._question = None

    @property
    def pending(self) -> asyncio.Future[str | None] | None:
        """The question that waits for an answer, if any."""
        return self._question

    def answer(self, line: str | None) -> bool:
        """Give ``line`` to the pending question; False when there is none."""
        if self._question is None or self._question.done():
            return False
        self._question.set_result(line)
        return True

    def close(self) -> None:
        """No more input: nothing can be answered from now on."""
        self._closed = True
        if self._question is not None and not self._question.done():
            self._question.set_exception(_InputClosed())


async def _input_loop(att: SessionAttachment, console: _Console) -> bool:
    """Read stdin lines and send them as prompts.

    A line answers the pending approval or question when there is one, and is
    sent as a ``prompt`` message otherwise.  An empty line is ignored.
    ``/interrupt`` is translated to a WebSocket interrupt message.

    Returns True when the user typed ``/quit``, False at the end of the input.

    We intentionally do NOT print a prompt character before reading.  The
    reader task streams server messages to the terminal concurrently, so any
    caret we print eagerly ends up on the same line as the next incoming frame
    (``> [ts] assistant:``) or gets overwritten.  The terminal already echoes
    keystrokes, so users can see what they're typing without a visible prompt.
    """
    while True:
        line = await console.next_line()
        if line is None:
            console.close()
            return False
        stripped = line.strip()
        if stripped == "/quit":
            return True
        if stripped == "/interrupt":
            question = console.pending
            try:
                await att.interrupt()
                _notice("interrupt sent")
            except Exception as e:
                _err(f"failed to send interrupt: {e}")
            # The agent does not wait for that answer any more. A request that
            # came in since is a new one.
            if question is not None and question is console.pending:
                console.answer(None)
            continue
        if console.answer(stripped) or not stripped:
            continue
        try:
            await att.send_prompt(stripped)
        except Exception as e:
            _err(f"failed to send prompt: {e}")


# ---------------------------------------------------------------------------
# Interactive approvals / questions
# ---------------------------------------------------------------------------

# Shell syntax that can hide a command from a check of its first words.
_SHELL_PUNCTUATION = frozenset("();<>|&")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TIMEOUT_DURATION_RE = re.compile(r"^\d+(\.\d+)?[smhd]?$")
_MAX_BASH_PREFIX_WORDS = 4
# The commands that get a session pattern. A pattern covers every option that
# can follow, so each of these must have none that runs another command: not
# ``find``, ``rg`` or ``go test``, for example.
_PLAIN_COMMANDS = frozenset((
    "basename", "cat", "cd", "cmp", "cut", "date", "df", "diff", "dirname", "du", "echo",
    "egrep", "fgrep", "file", "grep", "head", "id", "jq", "ls", "md5sum", "printf", "ps",
    "pwd", "readlink", "realpath", "sha1sum", "sha256sum", "stat", "tail", "tr", "uname",
    "uniq", "wc", "which", "whoami"))
_GIT_SUBCOMMANDS = frozenset(("blame", "diff", "log", "ls-files", "rev-parse", "show", "status"))
_LIMACHARLIE_VERBS = frozenset(("get", "list"))


def _can_approve_for_session(prefix: list[str]) -> bool:
    """Whether every command that starts with ``prefix`` is one of those above."""
    if not prefix:
        return False
    if prefix[0] == "git":
        return len(prefix) > 1 and prefix[1] in _GIT_SUBCOMMANDS
    if prefix[0] == "limacharlie":
        return not _LIMACHARLIE_VERBS.isdisjoint(prefix[2:])
    return prefix[0] in _PLAIN_COMMANDS


def _strip_command_wrapper(words: list[str]) -> list[str]:
    """Remove one layer of ``VAR=value`` or of a wrapper such as ``timeout 30``."""
    if not words:
        return words
    env = 0
    while env < len(words) and _ENV_ASSIGNMENT_RE.match(words[env]):
        env += 1
    if env:
        return words[env:]

    head, args = words[0], words[1:]
    if head == "timeout" and args and _TIMEOUT_DURATION_RE.match(args[0]):
        return args[1:]
    if head in ("time", "nohup"):
        return args
    if head == "nice":
        if len(args) >= 2 and args[0] == "-n":
            return args[2:]
        if args and re.match(r"^-\d+$", args[0]):
            return args[1:]
        return args
    if head == "stdbuf":
        while args and re.match(r"^-[ioe]", args[0]):
            args = args[1:]
        return args
    if head == "xargs" and args and not args[0].startswith("-"):
        return args
    return words


def _session_approval_pattern(tool_name: str, tool_input: Any) -> str | None:
    """The pattern that approves calls like this one for the whole session.

    The service approves later calls that match ``approval_pattern``, so a
    session approval without one is an approval of a single call.  The pattern
    is the tool's name, and for Bash the first words of the command up to its
    first option: ``git diff --stat`` gives ``Bash(git diff:*)``.  Only the
    first command counts when there are several, as in ``git status && make``.

    Returns ``None``, so that the call can only be approved once, for a command
    that ``_can_approve_for_session`` does not know and for one that no pattern
    describes, such as one with ``$(...)``.  The bare ``Bash`` would approve
    every command.
    """
    if tool_name != "Bash":
        return tool_name or None
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None

    # A new line starts another command, except after a backslash.
    command = command.replace("\\\n", "").replace("\n", " ; ")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None

    first: list[str] = []
    in_first = True
    for word in words:
        operator = bool(word) and set(word) <= _SHELL_PUNCTUATION
        if "`" in word or "$(" in word or word in ("{", "}") or (operator and set(word) & {"(", ")"}):
            return None
        if operator:
            if in_first and first and first[-1].isdigit() and word[0] in "<>":
                first.pop()  # the file descriptor of a redirection: 2>&1
            in_first = False
        elif in_first:
            first.append(word)

    while (reduced := _strip_command_wrapper(first)) != first:
        first = reduced

    prefix: list[str] = []
    for word in first[:_MAX_BASH_PREFIX_WORDS]:
        # The service compares the text of the command, quotes included.
        if word.startswith("-") or shlex.quote(word) != word:
            break
        prefix.append(word)
    if not _can_approve_for_session(prefix):
        return None
    return f"Bash({' '.join(prefix)}:*)"


async def _handle_approval(att: SessionAttachment, payload: dict,
                           console: _Console) -> None:
    request_id = payload.get("request_id", "")
    tool_name = payload.get("tool_name", "<unknown>")
    tool_input = payload.get("tool_input")
    pattern = _session_approval_pattern(tool_name, tool_input)
    click.echo(click.style(
        f"\nTool approval requested: {tool_name}",
        fg="yellow", bold=True,
    ))
    if tool_input is not None:
        click.echo(click.style(
            f"  input: {_oneline(json.dumps(tool_input))}",
            fg="yellow",
        ))
    if pattern:
        click.echo(click.style(
            f"  'session' approves every call that matches {pattern} "
            f"until the session ends",
            fg="yellow",
        ))

    answer = await console.ask("Approve? [y/n/session]" if pattern else "Approve? [y/n]")
    if answer is None:
        return
    answer = answer.lower()
    if answer in ("session", "s") and pattern:
        await att.approve_tool(request_id, True, scope="session", pattern=pattern)
        _notice(f"approved (session): {pattern}")
    elif answer in ("y", "yes", "session", "s"):
        await att.approve_tool(request_id, True, scope="once")
        _notice("approved (this call)")
    else:
        await att.approve_tool(request_id, False, scope="once",
                               message="denied by CLI user")
        _notice("denied")


async def _handle_question(att: SessionAttachment, payload: dict,
                           console: _Console) -> None:
    request_id = payload.get("request_id", "")
    questions = payload.get("questions") or []
    answers: dict[str, str] = {}

    for q in questions:
        header = q.get("header") or q.get("question", "question")
        prompt_text = q.get("question", header)
        options = q.get("options") or []
        multiple = bool(options and q.get("multiSelect"))

        click.echo(click.style(f"\nQuestion: {prompt_text}", fg="magenta", bold=True))
        for i, opt in enumerate(options, 1):
            line = f"  {i}. {_option_label(opt)}"
            desc = opt.get("description") if isinstance(opt, dict) else ""
            if desc:
                line += f" - {desc}"
            click.echo(click.style(line, fg="magenta"))

        prompt = "Answer"
        if options:
            prompt = "Choose one or more, such as 1,2" if multiple else "Choose"
        answer: str | None = ""
        while answer == "":
            answer = await console.ask(prompt)
        if answer is None:
            return
        answers[header] = _chosen_answer(answer, options, multiple)

    await att.answer_question(request_id, answers)


def _option_label(opt: Any) -> str:
    return str(opt.get("label") or "") if isinstance(opt, dict) else str(opt)


def _chosen_answer(answer: str, options: list, multiple: bool) -> str:
    """Turn option numbers into labels; anything else is the user's own text."""
    numbers = [n.strip() for n in answer.split(",")] if multiple else [answer]
    if options and all(n.isdecimal() and 1 <= int(n) <= len(options) for n in numbers):
        return ", ".join(_option_label(options[int(n) - 1]) for n in numbers)
    return answer


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

# System subtypes that are internal plumbing — noisy in the default
# live stream.  The list matches what the ai-sessions sdk_bridge and
# the Claude Code SDK emit as "this is what I just configured"
# housekeeping.  ``ai.py`` also reuses this set for history filtering.
_NOISY_SYSTEM_SUBTYPES: frozenset[str] = frozenset({
    # ai-sessions bridge plumbing
    "credential_diagnostics",
    "init_received",
    "claude_md_loaded",
    "claude_md_error",
    "user_mcp_servers_loaded",
    "mcp_config_debug",
    "mcp_servers_loaded",
    "mcp_servers_set",
    "oid_added_to_system_prompt",
    "ttl_added_to_system_prompt",
    "unknown_plugin",
    "plugins_resolved",
    "autoinit_loaded",
    "autoinit_error",
    "resuming_sdk_session",
    "model_set",
    # effort_adjusted / effort_skipped stay visible: the runner changed
    # or dropped the level the user asked for.
    "effort_set",
    "max_turns_set",
    "max_budget_set",
    "task_budget_set",
    "one_shot_mode_set",
    "permission_mode_set",
    "tools_configured",
    "system_prompt_set",
    "sdk_session_id",
    "session_patterns_loaded",
    # Claude SDK passthrough noise
    "hook_started",
    "hook_response",
    "hook_matched",
})

# Top-level message types treated as plumbing (not user-facing).
_NOISY_TYPES: frozenset[str] = frozenset({
    "session_status",
    "usage_delta",
    "sdk_session_id",
})


def _should_skip_message(msg: dict[str, Any], verbose: bool) -> bool:
    """Return True when ``msg`` is plumbing noise we hide by default.

    ``verbose=True`` disables every filter so the user can see the raw
    firehose.  Skips:

    * Known plumbing message types (session_status, usage_delta, ...).
    * ``system`` messages whose subtype is in the noisy set.
    * ``assistant`` frames with no extractable text (tool-use-only
      turns — the accompanying ``tool_use`` message already renders).
    * ``user`` frames with no extractable text (tool_result wrappers
      — the accompanying ``tool_result`` message already renders).
    * ``result`` frames without a human-readable summary/message.
    """
    if verbose:
        return False

    mtype = msg.get("type")
    payload = msg.get("payload") or {}

    if mtype in _NOISY_TYPES:
        return True

    if mtype == MSG_SYSTEM:
        subtype = payload.get("subtype", "")
        return subtype in _NOISY_SYSTEM_SUBTYPES

    if mtype == MSG_ASSISTANT:
        return not _extract_assistant_text(payload).strip()

    if mtype == MSG_USER:
        return not _extract_user_text(payload).strip()

    if mtype == MSG_RESULT:
        summary = payload.get("summary") or payload.get("message") or ""
        return not str(summary).strip()

    return False


def _format_timestamp(ts: str | None, verbose: bool) -> str:
    """Render the incoming ISO timestamp as a prefix.

    Default: ``[HH:MM:SS]`` — enough to eyeball ordering without
    swamping the line.  ``verbose=True`` preserves the full string so
    precise correlation with server logs remains possible.
    """
    if not ts:
        return ""
    if verbose:
        return f"[{ts}] "
    # ISO-8601: "YYYY-MM-DDTHH:MM:SS[.frac][+-ZZ:ZZ|Z]".  Grab HH:MM:SS.
    if "T" in ts:
        time_part = ts.split("T", 1)[1]
        return f"[{time_part[:8]}] "
    return f"[{ts}] "


def _render_message(msg: dict[str, Any], *, verbose: bool = False) -> None:
    mtype = msg.get("type")
    payload = msg.get("payload") or {}
    prefix = _format_timestamp(msg.get("timestamp"), verbose)

    if mtype == MSG_ASSISTANT:
        text = _extract_assistant_text(payload)
        click.echo(click.style(f"{prefix}assistant:", fg="cyan", bold=True))
        if text:
            click.echo(_indent(text))
        return

    if mtype == MSG_USER:
        text = _extract_user_text(payload)
        click.echo(click.style(f"{prefix}user:", fg="green", bold=True))
        if text:
            click.echo(_indent(text))
        return

    if mtype == MSG_TOOL_USE:
        name = payload.get("name", "<tool>")
        tid = payload.get("id", "")
        tool_in = _oneline(json.dumps(payload.get("input", {})))
        click.echo(click.style(
            f"{prefix}tool_use {name} ({tid}): {tool_in}",
            fg="yellow",
        ))
        return

    if mtype == MSG_TOOL_RESULT:
        tid = payload.get("tool_use_id", "")
        content = payload.get("content", "")
        if isinstance(content, (dict, list)):
            content = json.dumps(content)
        click.echo(click.style(
            f"{prefix}tool_result ({tid}):", fg="yellow", dim=True,
        ))
        if content:
            click.echo(_indent(_truncate(str(content), 4000)))
        return

    if mtype == MSG_SYSTEM:
        subtype = payload.get("subtype", "")
        text = payload.get("message") or payload.get("text") or ""
        tag = f"system[{subtype}]" if subtype else "system"
        click.echo(click.style(f"{prefix}{tag}: {_oneline(str(text))}", dim=True))
        return

    if mtype == MSG_ERROR:
        code = payload.get("code", "")
        message = payload.get("message", "")
        click.echo(click.style(
            f"{prefix}error [{code}]: {message}", fg="red", bold=True,
        ), err=True)
        return

    if mtype == MSG_SESSION_END:
        reason = payload.get("reason", "")
        exit_code = payload.get("exit_code")
        extra = f" (exit_code={exit_code})" if exit_code is not None else ""
        click.echo(click.style(
            f"{prefix}session ended: {reason}{extra}",
            fg="red", bold=True,
        ))
        return

    if mtype == MSG_RESULT:
        summary = payload.get("summary") or payload.get("message") or ""
        click.echo(click.style(f"{prefix}result: {summary}", fg="blue"))
        return

    if mtype == MSG_TOOL_APPROVAL_REQUEST:
        name = payload.get("tool_name", "<tool>")
        tool_in = _oneline(json.dumps(payload.get("tool_input", {})))
        click.echo(click.style(
            f"{prefix}approval requested for {name}: {tool_in}",
            fg="yellow", bold=True,
        ))
        return

    if mtype == MSG_ASK_USER_QUESTION:
        questions = payload.get("questions") or []
        headers = ", ".join(q.get("question", "?") for q in questions) or "?"
        click.echo(click.style(
            f"{prefix}question: {headers}", fg="magenta", bold=True,
        ))
        return

    # Unknown type: fall back to compact JSON.
    click.echo(click.style(
        f"{prefix}{mtype}: {_oneline(json.dumps(payload))}", dim=True,
    ))


def _extract_assistant_text(payload: dict) -> str:
    """Collapse an assistant/user content blocks array into text.

    Returns the concatenation of ``text`` blocks; non-text blocks
    (tool_use, tool_result, thinking) contribute nothing — a frame
    that carries only those yields an empty string, which the noise
    filter uses to drop the redundant "assistant:" header.

    Whitespace-only blocks are dropped and leading/trailing whitespace
    is stripped from the final result: Claude's first reply of a turn
    often opens with a couple of ``\\n`` characters that otherwise
    render as blank indented lines under the ``assistant:`` header.
    """
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif "text" in block and block.get("type") not in {"tool_use", "tool_result"}:
                    parts.append(str(block["text"]))
        return "\n".join(p for p in parts if p.strip()).strip()
    return str(content or "").strip()


def _extract_user_text(payload: dict) -> str:
    """Pull the human-readable text from a ``user`` payload.

    The server wraps prompt turns as ``{"content": [blocks...]}`` (same
    shape as assistant messages), but older tests and a few code paths
    still pass ``{"text": "..."}``; accept both so nothing regresses.
    Tool-result wrappers (no text blocks) collapse to ``""``, which
    the noise filter uses to drop them.
    """
    if "text" in payload and "content" not in payload:
        return str(payload.get("text") or "")
    return _extract_assistant_text(payload)


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines() or [""])


def _oneline(text: str, limit: int = 500) -> str:
    collapsed = " ".join(text.split())
    return _truncate(collapsed, limit)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def _print_banner(text: str) -> None:
    click.echo(click.style(f"--- {text} ---", dim=True), err=True)


def _notice(text: str) -> None:
    click.echo(click.style(text, dim=True), err=True)


def _err(text: str) -> None:
    click.echo(click.style(text, fg="red", bold=True), err=True)
