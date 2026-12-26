"""``limacharlie ai session attach --interactive``, run as a user runs it.

A real process with its own stdin talks to a real WebSocket server that, like
the service, matches an answer to its request on ``request_id``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import websockets

from limacharlie.commands._ai_attach import _chosen_answer, _Console, _input_loop

# Only stops a hung test. Nothing here waits for time to pass.
HANG_GUARD_SECONDS = 60

_CHILD = """
import sys
from types import SimpleNamespace
from limacharlie.commands._ai_attach import run_attach
from limacharlie.sdk.ai_session import SessionAttachment

ai = SimpleNamespace(client=SimpleNamespace(get_jwt=lambda: "jwt"))
sdk = SimpleNamespace(attach_session=lambda sid, read_only: SessionAttachment(
    ai, sid, read_only=read_only, base_url=sys.argv[1]))
sys.exit(run_attach(sdk, "sid-1", read_only=False, interactive=True,
                    show_history=False, raw=False))
"""

APPROVAL = {
    "type": "tool_approval_request",
    "payload": {"request_id": "req-1", "tool_name": "WebFetch",
                "tool_input": {"url": "https://example.com"}},
}
QUESTION = {
    "type": "ask_user_question",
    "payload": {"request_id": "req-2", "questions": [
        {"header": "Database", "question": "Which database?", "multiSelect": False,
         "options": [{"label": "production"}, {"label": "staging"}]},
        {"header": "Regions", "question": "Which regions?", "multiSelect": True,
         "options": [{"label": "us"}, {"label": "eu"}, {"label": "ca"}]},
    ]},
}


class Chat:
    """The attached process, and what the service receives from it."""

    def __init__(self, process, ws, received) -> None:
        self.process = process
        self.ws = ws
        self.received: asyncio.Queue[dict] = received

    async def shown(self, text: str) -> str:
        """Read the terminal up to and including ``text``."""
        return (await self.process.stdout.readuntil(text.encode())).decode()

    async def type(self, line: str) -> None:
        self.process.stdin.write(line.encode() + b"\n")
        await self.process.stdin.drain()

    async def show(self, message: dict) -> None:
        await self.ws.send(json.dumps(message))

    async def exited(self) -> tuple[int, str]:
        """Exit code and stderr of the process. Its stdin stays open."""
        code = await self.process.wait()
        return code, (await self.process.stderr.read()).decode()


def attached(scenario) -> Any:
    """Run ``scenario(chat)`` against an attached process."""

    async def main():
        received: asyncio.Queue[dict] = asyncio.Queue()
        connected: asyncio.Future = asyncio.get_running_loop().create_future()

        async def serve(ws, *_):
            connected.set_result(ws)
            async for raw in ws:
                received.put_nowait(json.loads(raw))

        async with websockets.serve(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", _CHILD, f"http://127.0.0.1:{port}",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                return await scenario(Chat(process, await connected, received))
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()

    return asyncio.run(asyncio.wait_for(main(), HANG_GUARD_SECONDS))


@pytest.mark.parametrize("typed, payload", [
    ("y", {"request_id": "req-1", "approved": True, "approval_scope": "once"}),
    ("session", {"request_id": "req-1", "approved": True, "approval_scope": "session",
                 "approval_pattern": "WebFetch"}),
    ("n", {"request_id": "req-1", "approved": False, "approval_scope": "once",
           "message": "denied by CLI user"}),
    ("", {"request_id": "req-1", "approved": False, "approval_scope": "once",
          "message": "denied by CLI user"}),
])
def test_approval_reaches_the_request(typed, payload):
    async def scenario(chat):
        await chat.show(APPROVAL)
        prompt = await chat.shown("Approve? [y/n/session]: ")
        assert "approves every call of WebFetch" in prompt
        await chat.type(typed)
        assert await chat.received.get() == {
            "type": "tool_approval_response", "payload": payload}
        # The next line is a prompt again.
        await chat.type("thanks")
        assert await chat.received.get() == {
            "type": "prompt", "payload": {"text": "thanks"}}

    attached(scenario)


@pytest.mark.parametrize("typed", ["y", "session"])
@pytest.mark.parametrize("tool", [{"tool_name": "Bash"}, {}])
def test_bash_or_an_unnamed_tool_is_only_approved_once(tool, typed):
    async def scenario(chat):
        await chat.show({"type": "tool_approval_request", "payload": {
            "request_id": "req-1", "tool_input": {"command": "ls"}, **tool}})
        await chat.shown("Approve? [y/n]: ")
        await chat.type(typed)
        assert (await chat.received.get())["payload"] == {
            "request_id": "req-1", "approved": True, "approval_scope": "once"}

    attached(scenario)


def test_answers_reach_the_question():
    async def scenario(chat):
        await chat.show(QUESTION)
        await chat.shown("Choose: ")
        await chat.type("2")
        await chat.shown("such as 1,2: ")
        await chat.type("1, 3")
        assert await chat.received.get() == {
            "type": "ask_user_question_response",
            "payload": {"request_id": "req-2",
                        "answers": {"Database": "staging", "Regions": "us, ca"}},
        }

    attached(scenario)


@pytest.mark.parametrize("pending", [None, APPROVAL])
def test_quit_detaches(pending):
    async def scenario(chat):
        if pending:
            await chat.show(pending)
            await chat.shown("Approve? [y/n/session]: ")
        await chat.type("/quit")
        code, stderr = await chat.exited()
        assert code == 0, stderr
        assert "Detached." in stderr
        assert "Fatal" not in stderr
        assert chat.received.empty()

    attached(scenario)


def test_session_end_ends_the_command_without_a_key_press():
    async def scenario(chat):
        await chat.show({"type": "session_end", "payload": {"reason": "completed"}})
        code, stderr = await chat.exited()
        assert code == 0, stderr
        assert "Fatal" not in stderr

    attached(scenario)


def test_interrupt_withdraws_the_pending_approval():
    async def scenario(chat):
        await chat.show(APPROVAL)
        await chat.shown("Approve? [y/n/session]: ")
        await chat.type("/interrupt")
        assert await chat.received.get() == {"type": "interrupt"}
        await chat.type("do it differently")
        assert await chat.received.get() == {
            "type": "prompt", "payload": {"text": "do it differently"}}

    attached(scenario)


def test_piped_input_keeps_showing_the_stream():
    async def scenario(chat):
        await chat.type("summarise")
        chat.process.stdin.close()
        assert (await chat.received.get())["payload"] == {"text": "summarise"}
        await chat.show({"type": "assistant", "payload": {
            "content": [{"type": "text", "text": "here it is"}]}})
        await chat.shown("here it is")
        await chat.show({"type": "session_end", "payload": {"reason": "completed"}})
        assert (await chat.exited())[0] == 0

    attached(scenario)


def test_approval_after_the_input_ended_is_not_answered():
    async def scenario(chat):
        await chat.type("summarise")
        chat.process.stdin.close()
        await chat.received.get()
        await chat.show(APPROVAL)
        code, stderr = await chat.exited()
        assert code == 1
        assert "input is closed" in stderr
        assert chat.received.empty()

    attached(scenario)


@pytest.mark.parametrize("typed, multiple, answer", [
    ("1", False, "us"),
    ("9", False, "9"),
    ("1,2", False, "1,2"),
    ("2,1", True, "eu, us"),
    ("1,9", True, "1,9"),
    ("somewhere else", True, "somewhere else"),
])
def test_chosen_answer(typed, multiple, answer):
    assert _chosen_answer(typed, [{"label": "us"}, "eu"], multiple) == answer


def test_interrupt_leaves_a_request_that_came_in_meanwhile():
    async def main():
        console = _Console()
        asked: list[asyncio.Task] = []

        async def interrupt():
            # The next request arrives while the interrupt is being sent.
            asked.append(asyncio.create_task(console.ask("Approve?")))
            await asyncio.sleep(0)

        writer = asyncio.create_task(
            _input_loop(SimpleNamespace(interrupt=interrupt), console))
        for line in ("/interrupt", "y", "/quit"):
            console._lines.put_nowait(line)
        assert await writer is True
        assert await asked[0] == "y"

    asyncio.run(main())
