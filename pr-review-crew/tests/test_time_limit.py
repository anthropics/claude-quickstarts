"""The run's clock stops a step on Managed Agents: a cancel stays a cancel through the event stream's
close, meter() and a step that catches Stopped. The real one_session and meter, against a stand-in
API whose session never answers. Offline: no key, no network."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
pytest.importorskip("anthropic")
import managed  # noqa: E402
import managed_tools as kit  # noqa: E402
import sandbox  # noqa: E402

SHAPE = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}


class SilentAPI:
    """Takes the step's message and then sends nothing more, as a session that hangs would."""

    def __init__(self):
        self.queue, self.history, self.deleted, n = asyncio.Queue(), [], [], [0]

        def event(kind):
            n[0] += 1
            return NS(id=f"ev{n[0]}", type=kind)

        async def send(sid, events):
            for e in (
                event("user." + events[0]["type"].split(".")[1]),
                event("session.status_running"),
            ):
                self.history.append(e)
                self.queue.put_nowait(e)

        async def stream(sid, timeout=None):
            api = self

            class Stream:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return await api.queue.get()

            return Stream()

        async def listed(sid, limit=100):
            for e in list(self.history):
                yield e

        async def create(**k):
            return NS(id="sess1")

        async def delete(sid):
            self.deleted.append(sid)

        async def nothing(*a, **k):
            return NS(usage=None)

        events = NS(send=send, stream=stream, list=listed)
        self.beta = NS(
            sessions=NS(
                create=create, retrieve=nothing, update=nothing, delete=delete, events=events
            )
        )

    async def close(self):
        pass

    def with_options(self, **k):
        return self


def test_the_clock_stops_a_step_that_catches_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(kit, "SESSIONS", {})

    async def agent_for(api, spec, name):
        return {"type": "agent", "id": "agent1", "version": 1}, "env1"

    async def allow(call, tool_use_id, context):
        return {}

    monkeypatch.setattr(kit, "agent_for", agent_for)
    api = SilentAPI()
    monkeypatch.setattr(managed, "AsyncAnthropic", lambda **k: api)
    pr = NS(
        log=lambda line: None,
        closers=[],
        home=tmp_path,
        rows=[],
        steps={},
        spent=0.0,
        session_usd={},
    )
    s = {
        "model": "claude-sonnet-5-5",
        "system": "sys",
        "tools": ["Read"],
        "cwd": tmp_path,
        "schema": SHAPE,
        "hooks": {"PreToolUse": [NS(matcher="Read", hooks=[allow])]},
        "id": None,
        "turns": 10,
        "grant": 1.0,
    }
    went_on = []

    async def skeptic():  # as the skeptic and review steps do: no answer, and the run goes on
        try:
            await sandbox.meter(pr, "skeptic", s, managed.query_managed(pr, "skeptic", "go", s))
        except sandbox.Stopped:
            went_on.append(True)
            await asyncio.sleep(1)

    async def clock():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(skeptic(), 0.5)  # within_minutes' clock

    asyncio.run(clock())
    assert not went_on, "the clock's cancel became Stopped, and the step went on"
    assert (
        pr.rows and "cut by the clock" in pr.rows[-1]["note"]
    )  # what its requests cost still counts


def test_meter_keeps_the_clocks_cancel_when_closing_raises(tmp_path):
    """Whatever error a stream raises while the clock's cancel is on its way, meter() passes on the cancel."""
    pr = NS(log=lambda line: None, rows=[], steps={}, spent=0.0, session_usd={})
    s = {"model": "claude-sonnet-5-5", "grant": 1.0, "turns": 10}

    async def stream():
        try:
            await asyncio.sleep(3600)
            yield None
        except asyncio.CancelledError:
            raise RuntimeError("aclose(): asynchronous generator is already running") from None

    async def step():
        try:
            await sandbox.meter(pr, "review", s, stream())
        except sandbox.Stopped:
            return "went on"

    async def clock():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(step(), 0.2)

    asyncio.run(clock())
    assert "cut by the clock" in pr.rows[-1]["note"]


def test_meter_keeps_the_cancel_when_it_arrives_while_the_stream_closes():
    """The stream ended; the clock cancels while closing it, and closing raises an ordinary error."""
    pr = NS(log=lambda line: None, rows=[], steps={}, spent=0.0, session_usd={})
    s = {"model": "claude-sonnet-5-5", "grant": 1.0, "turns": 10}

    class Closing:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise RuntimeError("closing failed") from None

    async def step():
        try:
            await sandbox.meter(pr, "review", s, Closing())
        except sandbox.Stopped:
            return "went on"

    async def clock():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(step(), 0.2)

    asyncio.run(clock())


def test_the_event_stream_does_not_reconnect_after_the_clocks_cancel():
    """Closing the HTTP stream raises a transport error while the cancel is on its way: no reconnect."""
    import threading

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            raise kit.httpx2.ReadError("closed mid-read")

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(3600)

    async def stream(sid, timeout=None):
        return Stream()

    async def listed(sid, limit=100):
        return
        yield

    async def start():
        pass

    api = NS(beta=NS(sessions=NS(events=NS(stream=stream, list=listed))))
    ended = []

    async def clock():
        gen = kit.events(api, "sess1", set(), start, lambda: None)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gen.__anext__(), 0.3)
        ended.append(True)

    runner = threading.Thread(target=lambda: asyncio.run(clock()), daemon=True)
    runner.start()
    runner.join(5)
    assert ended, "the cancelled step was still reconnecting after 5 s"
