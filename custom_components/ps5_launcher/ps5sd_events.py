"""Optional PS5SD event stream; only retain non-sensitive workload data."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import OrderedDict
from typing import Any, Callable

import aiohttp

EVENT_PATH = "/ps5sd/v1/events"
MAX_EVENT_BYTES = 262144


class PS5SDEvents:
    """Consume a single stream while the coordinator confirms PS5SD is active."""

    def __init__(self, session: aiohttp.ClientSession, url: str, key: str,
                 changed: Callable[[], None], completed: Callable[[dict], None]) -> None:
        self.session, self.url, self.key = session, url, key
        self.changed, self.completed = changed, completed
        self.task: asyncio.Task | None = None
        self.connected = False
        self.unsupported = False
        self.progress: dict[str, Any] | None = None
        self.progress_at = 0.0
        self.jobs: tuple[int, int] | None = None
        self._seen: OrderedDict[tuple, None] = OrderedDict()

    def start(self) -> None:
        if self.task is None and not self.unsupported:
            self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.connected = False
        self.progress = self.jobs = None
        self.unsupported = False
        self.changed()

    def handle(self, event: str, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if event == "jobs":
            jobs = data.get("jobs")
            if not isinstance(jobs, list) or not all(isinstance(j, dict) and j.get("status") in
                    ("queued", "generating", "completed", "failed", "cancelled") for j in jobs):
                self.jobs = None
            else:
                self.jobs = (sum(j["status"] == "queued" for j in jobs),
                             sum(j["status"] == "generating" for j in jobs))
                if not self.jobs[1]:
                    self.progress = None
            self.changed()
        elif event == "progress":
            step, steps = data.get("step"), data.get("steps")
            if type(step) is not int or type(steps) is not int or steps <= 0 or not 0 <= step <= steps:
                return
            job = data.get("job")
            kind = data.get("kind")
            self.progress = {"step": step, "steps": steps,
                             "job_id": job if isinstance(job, str) else None,
                             "kind": kind if isinstance(kind, str) else None}
            self.progress_at = time.monotonic()
            eta = data.get("eta_seconds")
            if type(eta) in (int, float) and math.isfinite(eta) and eta >= 0:
                self.progress["phase_eta_seconds"] = eta
            self.changed()
        elif event == "job":
            job, status = data.get("id"), data.get("status")
            if not isinstance(job, str) or not job or status not in ("completed", "failed", "cancelled"):
                return
            # The server provides no replay cursor. Retain a bounded set across reconnects.
            identity = job
            duplicate = identity in self._seen
            if not duplicate:
                self._seen[identity] = None
                if len(self._seen) > 1024:
                    self._seen.popitem(last=False)
                kind = data.get("kind")
                self.completed({"job_id": job, "status": status,
                                "kind": kind if isinstance(kind, str) else None})
            if self.progress and self.progress.get("job_id") == job:
                self.progress = None
                self.changed()

    async def _run(self) -> None:
        delay = 1
        headers = {"Accept": "text/event-stream"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        while True:
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=45)
                async with self.session.get(self.url + EVENT_PATH, headers=headers, timeout=timeout,
                                            allow_redirects=False) as response:
                    if response.status in (404, 405, 501):
                        self.unsupported = True
                        return
                    if response.status in (401, 403, 429):
                        # Do not repeatedly submit rejected credentials or ignore rate limiting.
                        try:
                            delay = max(300 if response.status != 429 else 60,
                                        int(response.headers.get("Retry-After", "0")))
                        except ValueError:
                            delay = 300
                        raise aiohttp.ClientError("PS5SD stream access denied")
                    response.raise_for_status()
                    if response.content_type != "text/event-stream":
                        self.unsupported = True
                        return
                    self.connected = True
                    self.changed()
                    event, lines, size = "message", [], 0
                    async for raw in response.content:
                        size += len(raw)
                        if size > MAX_EVENT_BYTES:
                            raise ValueError("PS5SD event too large")
                        line = raw.decode("utf-8").rstrip("\r\n")
                        if not line:
                            if lines:
                                try:
                                    self.handle(event, json.loads("\n".join(lines)))
                                except (ValueError, TypeError):
                                    pass
                            event, lines, size = "message", [], 0
                            delay = 1
                        elif line.startswith("event:"):
                            event = line[6:].lstrip(" ")
                        elif line.startswith("data:"):
                            lines.append(line[5:].lstrip(" "))
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, ValueError):
                pass
            finally:
                self.connected = False
                self.jobs = self.progress = None
                self.changed()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    def fresh_progress(self) -> dict[str, Any] | None:
        """Synchronous jobs have no completion event; expire old phase readings."""
        if self.progress and time.monotonic() - self.progress_at > 45:
            self.progress = None
        return self.progress
