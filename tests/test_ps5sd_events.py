"""PS5SD stream lifecycle, privacy and phase semantics."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.ps5_launcher.ps5sd_events import PS5SDEvents


def monitor():
    updates, events = [], []
    stream = PS5SDEvents(None, "http://console:7860", "key", lambda: updates.append(True), events.append)
    return stream, updates, events


def test_phase_progress_and_private_payloads():
    stream, _, events = monitor()
    stream.handle("jobs", {"jobs": [{"status": "generating", "prompt": "secret"}]})
    assert stream.jobs == (0, 1)
    stream.handle("progress", {"job": None, "kind": "img_gen", "step": 2, "steps": 4,
                               "eta_seconds": 10, "prompt": "secret", "image": "secret"})
    assert stream.progress == {"job_id": None, "kind": "img_gen", "step": 2, "steps": 4,
                               "phase_eta_seconds": 10}
    stream.handle("progress", {"job": None, "step": 1, "steps": 8})
    assert stream.progress["step"] == 1  # a subsequent phase can restart at one
    stream.progress_at = time.monotonic() - 46
    assert stream.fresh_progress() is None
    stream.handle("job", {"id": "a", "status": "failed", "kind": "img_gen",
                          "error": {"message": "secret"}, "saved": ["private.png"]})
    stream.handle("job", {"id": "a", "status": "failed", "completed": 42})
    stream.handle("job", {"status": "completed"})
    assert events == [{"job_id": "a", "status": "failed", "kind": "img_gen"}]


class Response:
    def __init__(self, status, lines=(), hold=None):
        self.status, self.lines, self.hold = status, lines, hold
        self.headers = {}
        self.content_type = "text/event-stream"
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        assert self.status == 200

    def __aiter__(self):
        async def lines():
            for line in self.lines:
                yield line
            if self.hold:
                await self.hold.wait()
        return lines()


async def test_disconnect_reconnect_deduplicates_and_stop_closes(monkeypatch):
    stream, _, events = monitor()
    received = asyncio.Event()
    stream.completed = lambda data: (events.append(data), received.set())
    hold = asyncio.Event()
    lines = [b"event: job\n", b'data: {"id":"a","status":"completed"}\n', b"\n"]
    session = SimpleNamespace(get=MagicMock(side_effect=[Response(200, lines), Response(200, lines, hold)]))
    stream.session = session
    original_sleep = asyncio.sleep
    async def quick_sleep(delay):
        await original_sleep(0)
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd_events.asyncio.sleep", quick_sleep)
    stream.start()
    for _ in range(20):
        await original_sleep(0)
        if session.get.call_count == 2:
            break
    assert session.get.call_count == 2
    await original_sleep(0)
    assert len(events) == 1 and stream.connected
    assert session.get.call_args.kwargs["allow_redirects"] is False
    await stream.stop()
    assert stream.task is None and not stream.connected and stream.progress is None


@pytest.mark.parametrize("status", [404, 405, 501])
async def test_unsupported_stream_is_not_retried(status):
    stream, _, _ = monitor()
    stream.session = SimpleNamespace(get=MagicMock(return_value=Response(status)))
    stream.start()
    await stream.task
    assert stream.unsupported and stream.session.get.call_count == 1
    await stream.stop()
    assert not stream.unsupported


async def test_auth_failure_waits_before_retry(monkeypatch):
    stream, _, _ = monitor()
    stream.session = SimpleNamespace(get=MagicMock(return_value=Response(401)))
    delays = []
    async def wait(delay):
        delays.append(delay)
        raise asyncio.CancelledError
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd_events.asyncio.sleep", wait)
    stream.start()
    with pytest.raises(asyncio.CancelledError):
        await stream.task
    assert delays == [300]
    await stream.stop()
