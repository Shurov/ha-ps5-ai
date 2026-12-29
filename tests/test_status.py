"""Operation outcomes remain independent of observed app readiness."""

from __future__ import annotations

import time
from types import SimpleNamespace

from custom_components.ps5_launcher import ActiveApp, PS5Coordinator


def status(failure_age: float | None, ready: bool) -> str:
    fake = SimpleNamespace(
        pending=None,
        failure=None if failure_age is None else ("http://ps5.home:8081/health did not answer 200 within 420 s", time.monotonic() - failure_age),
        data={"console": "ready", "app_running": True, "app_ready": ready},
        client=SimpleNamespace(ready_url="http://ps5.home:8081/health"),
    )
    return PS5Coordinator.status.fget(fake)


def test_failure_shown_while_the_model_is_not_ready():
    assert status(10, ready=False).startswith("Failed: ")


def test_unidentified_ready_model_does_not_hide_failure():
    assert status(10, ready=True).startswith("Failed: ")


def test_only_the_requested_ready_target_hides_the_failure():
    fake = SimpleNamespace(pending=None, failure=("timeout", time.monotonic()),
        last_operation={"name": "model switch", "target_title": "text", "target_model": "new"},
        data={"console": "ready", "app_running": True, "app_ready": True,
              "active_app": ActiveApp("PS5LM", "text", "old", True)},
        client=SimpleNamespace(ready_url="health"))
    assert PS5Coordinator.status.fget(fake) == "Failed: timeout"
    fake.data["active_app"] = ActiveApp("PS5SD", "image", "new", True)
    assert PS5Coordinator.status.fget(fake) == "Failed: timeout"
    fake.data["active_app"] = ActiveApp("PS5LM", "text", "new", True)
    assert PS5Coordinator.status.fget(fake) == "Model ready"
    assert fake.last_operation["name"] == "model switch"


def test_old_failure_expires():
    assert status(10_000, ready=False) == "Loading the model"


# -- a sandbox left behind must not look like a running app -----------------------------------------------------------
class _Client:
    ready_url = "http://ps5.home:8081/health"

    def __init__(self, sandbox, answers, process):
        self._sandbox, self._answers, self._process = sandbox, answers, process
        self.process_reads = 0

    def app_running(self):
        return self._sandbox

    def is_ready(self):
        return self._answers

    def app_process_alive(self):
        self.process_reads += 1
        return self._process


async def _app_state(client):
    async def run(func):
        return func()

    fake = SimpleNamespace(hass=SimpleNamespace(async_add_executor_job=run), client=client)
    return await PS5Coordinator._app_state(fake)


async def test_sandbox_probe_does_not_read_exporter_when_unready():
    client = _Client(sandbox=True, answers=False, process=False)
    assert await _app_state(client) == (True, False)
    assert client.process_reads == 0


async def test_loading_model_with_a_live_process_is_running():
    assert await _app_state(_Client(sandbox=True, answers=False, process=True)) == (True, False)


async def test_unknown_process_state_keeps_the_sandbox_answer():
    assert await _app_state(_Client(sandbox=True, answers=False, process=None)) == (True, False)


async def test_answering_model_never_reads_the_exporter():
    client = _Client(sandbox=True, answers=True, process=False)
    assert await _app_state(client) == (True, True)
    assert client.process_reads == 0


async def test_no_sandbox_means_not_running():
    assert await _app_state(_Client(sandbox=False, answers=False, process=True)) == (False, None)


# -- an operation the console interrupted is not shown as a failure ------------------------------------------------------
async def test_interrupted_start_shows_the_real_state_not_a_failure():
    import asyncio
    from custom_components.ps5_launcher.ps5client import PS5Interrupted

    async def work():
        raise PS5Interrupted("the console went to rest mode or off while the model was loading")

    async def refresh():
        pass

    fake = SimpleNamespace(op_lock=asyncio.Lock(), failure=None, pending=None, step="", last_result=None,
                           async_update_listeners=lambda: None, async_request_refresh=refresh,
                           client=SimpleNamespace(host="ps5.home"))
    await PS5Coordinator._operation(fake, "app_on", "Starting", work)  # does not raise
    assert fake.failure is None and fake.last_result.startswith("stopped:") and fake.pending is None
    assert fake.last_operation["outcome"] == "cancelled"
    assert fake.last_operation["error"]


async def test_failed_launch_records_target_and_preserves_old_ready_model():
    import asyncio
    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.ps5_launcher.ps5client import PS5Error

    async def fail():
        raise PS5Error("launch timed out")

    fake = SimpleNamespace(op_lock=asyncio.Lock(), failure=None, pending=None, step="", last_result=None,
        async_update_listeners=lambda: None, async_request_refresh=lambda: asyncio.sleep(0),
        client=SimpleNamespace(host="ps5.home", ready_url="health"),
        data={"console": "ready", "app_running": True, "app_ready": True,
              "active_app": ActiveApp("PS5LM", "text", "old", True)})
    with pytest.raises(HomeAssistantError, match="launch timed out"):
        await PS5Coordinator._operation(fake, "app_on", "Starting", fail, target_title="image")
    assert PS5Coordinator.status.fget(fake) == "Failed: launch timed out"
    assert fake.last_operation == {"name": "app_on", "outcome": "failed", "target_title": "image",
                                   "target_model": None, "error": "launch timed out",
                                   "completed_at": fake.last_operation["completed_at"]}
    fake.data["active_app"] = ActiveApp("PS5SD", "image", "new", True)
    assert PS5Coordinator.status.fget(fake) == "PS5SD model ready"
    assert fake.last_operation["outcome"] == "failed"


async def test_failed_image_switch_survives_fallback_and_success_replaces_record():
    import asyncio
    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.ps5_launcher.ps5client import PS5Error

    fake = SimpleNamespace(op_lock=asyncio.Lock(), failure=None, pending=None, step="", last_result=None,
        async_update_listeners=lambda: None, async_request_refresh=lambda: asyncio.sleep(0),
        client=SimpleNamespace(host="ps5.home"), data={"console": "ready",
            "active_app": ActiveApp("PS5SD", "image", "old", True)})
    async def fail():
        raise PS5Error("out of memory")
    with pytest.raises(HomeAssistantError):
        await PS5Coordinator._operation(fake, "ps5sd model switch", "Switching", fail,
                                        target_title="image", target_model="new")
    assert PS5Coordinator.status.fget(fake) == "Failed: out of memory"
    assert fake.last_operation["target_model"] == "new"
    await PS5Coordinator._operation(fake, "ps5sd model switch", "Switching", lambda: asyncio.sleep(0),
                                    target_title="image", target_model="old")
    assert fake.last_operation["outcome"] == "success"
    assert fake.last_operation["error"] is None
