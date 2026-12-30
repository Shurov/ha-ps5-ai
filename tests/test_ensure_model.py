"""Workload-aware ensure_model orchestration."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from custom_components.ps5_launcher.backends import ActiveApp
from custom_components.ps5_launcher.ensure_model import _launch_guard, ensure_model
from custom_components.ps5_launcher.ps5client import PS5Error
from custom_components.ps5_launcher.ps5sd import PS5SDLibrary


def test_service_descriptions_are_valid_yaml():
    path = Path(__file__).resolve().parents[1] / "custom_components" / "ps5_launcher" / "services.yaml"
    services = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert {"app", "model_id", "busy_policy", "timeout", "wait"} <= services["ensure_model"]["fields"].keys()


@pytest.fixture
def console():
    async def executor(func, *args):
        return func(*args)

    client, image = MagicMock(), MagicMock()
    client.title_id, client.ready_url = "text", "http://text/health"
    client.auth_denied, client.denied_reason = False, None
    client.loaded_model.return_value = "text-model"
    client.list_models.return_value = ["text-model", "new-model"]
    client.fleet_worker.return_value = None
    client.build_app_args_for_model.return_value = "args"
    image.ready_url = "http://image/auth"
    image.library.return_value = PS5SDLibrary({"Image": "image-id"}, "image-id")
    c = SimpleNamespace(
        client=client, ps5sd=image, hass=SimpleNamespace(async_add_executor_job=executor),
        op_lock=asyncio.Lock(), cancel_ensure=threading.Event(), ensure_epoch=0, pending=None, step="",
        async_update_listeners=MagicMock(), async_request_refresh=AsyncMock(), _progress=MagicMock(),
        _async_update_data=AsyncMock(),
    )
    return c


def text_state(model="text-model", busy=False):
    return {"console": "ready", "app_identity": "running", "busy": busy,
            "active_app": ActiveApp("PS5LM", "text", model, True), "ps5sd": None}


def image_state(loaded="image-id", busy=False):
    library = PS5SDLibrary({"Image": "image-id", "Other": "other"}, loaded)
    return {"console": "ready", "app_identity": "running", "busy": busy,
            "active_app": ActiveApp("PS5SD", "image", library.loaded_label, True), "ps5sd": library}


async def test_work_runs_before_console_lock_is_released(console):
    console._async_update_data.return_value = image_state()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def work(cancel):
        assert console.op_lock.locked()
        entered.set()
        await finish.wait()
        return "completed"

    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 10, work=work))
    await entered.wait()
    other = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert other["status"] == "failed"
    finish.set()
    result = await task
    assert result["ready"] and result["value"] == "completed"
    assert not console.op_lock.locked()


async def test_work_cancellation_retains_lock_until_unwound(console):
    console._async_update_data.return_value = image_state()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def work(cancel):
        entered.set()
        await finish.wait()
        assert cancel.is_set()

    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 10, work=work))
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert console.cancel_ensure.is_set() and console.op_lock.locked()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not console.op_lock.locked()


async def test_work_failure_does_not_report_ready(console):
    console._async_update_data.return_value = image_state()

    async def work(cancel):
        raise RuntimeError("sensitive backend details")

    result = await ensure_model(console, "PS5SD", "image-id", "wait", 10, work=work)
    assert not result["ready"] and result["status"] == "failed"
    assert "sensitive" not in result["error"]
    assert not console.op_lock.locked()


async def test_work_timeout_waits_for_cleanup_before_unlocking(console):
    console._async_update_data.return_value = image_state()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def work(cancel):
        entered.set()
        await finish.wait()
        assert cancel.is_set()

    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 0.02, work=work))
    await entered.wait()
    await asyncio.sleep(0.05)
    assert console.op_lock.locked() and console.cancel_ensure.is_set()
    finish.set()
    result = await task
    assert result["status"] == "timeout" and not result["ready"]
    assert not console.op_lock.locked()


async def test_work_is_not_run_if_preparation_fails(console):
    console._async_update_data.return_value = image_state(busy=True)
    work = AsyncMock()
    result = await ensure_model(console, "PS5SD", "other", "reject", 10, work=work)
    assert result["status"] == "failed"
    work.assert_not_awaited()


@pytest.mark.parametrize("app,model,state", [
    ("PS5LM", "text-model", text_state()),
    ("PS5SD", "image-id", image_state()),
])
async def test_already_ready_does_not_interrupt_work(console, app, model, state):
    state["busy"] = True
    console._async_update_data.return_value = state
    result = await ensure_model(console, app, model, "reject", 10)
    assert result == {"ready": True, "app": app, "model_id": model, "changed": False, "status": "ready"}
    console.client.start.assert_not_called()
    console.ps5sd.switch_model.assert_not_called()


async def test_qualified_id_and_backend_mismatch(console):
    console._async_update_data.return_value = image_state()
    result = await ensure_model(console, "PS5SD", "ps5sd:image-id", "reject", 10)
    assert result["ready"] and result["model_id"] == "ps5sd:image-id"
    console._async_update_data.reset_mock()
    result = await ensure_model(console, "PS5SD", "ps5lm:image-id", "reject", 10)
    assert result["status"] == "failed" and "does not match" in result["error"]
    console._async_update_data.assert_not_awaited()


@pytest.mark.parametrize("busy", [True, None])
async def test_reject_never_switches_busy_or_unknown_work(console, busy):
    console._async_update_data.return_value = image_state(busy=busy)
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed" and not result["changed"]
    console.ps5sd.switch_model.assert_not_called()


async def test_switch_image_and_verify(console):
    before, after = image_state(), image_state("other")
    console._async_update_data.side_effect = [before, before, after]
    console.ps5sd.library.side_effect = [before["ps5sd"], after["ps5sd"]]
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["ready"] and result["changed"]
    console.ps5sd.switch_model.assert_called_once_with("other", console.cancel_ensure)
    assert not console.op_lock.locked()


async def test_switch_text_and_verify(console):
    console._async_update_data.side_effect = [text_state(), text_state(), text_state(), text_state("new-model")]
    console.client.loaded_model.side_effect = ["text-model", "text-model", "new-model"]
    result = await ensure_model(console, "PS5LM", "new-model", "reject", 10)
    assert result["ready"] and result["changed"]
    console.client.stop_app.assert_called_once()
    console.client.start.assert_called_once()


async def test_timeout_and_lock_release(console):
    console._async_update_data.return_value = text_state(busy=True)
    result = await ensure_model(console, "PS5SD", "image-id", "wait", 0.01)
    assert result["status"] == "timeout"
    assert not console.op_lock.locked()
    console.client.start.assert_not_called()


async def test_controller_change_after_switch_is_failure(console):
    before, other = image_state(), text_state()
    console._async_update_data.side_effect = [before, before, other]
    console.ps5sd.library.side_effect = [before["ps5sd"], image_state("other")["ps5sd"]]
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed" and not result["ready"]


async def test_reject_concurrent_operation(console):
    async with console.op_lock:
        result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed"
    console._async_update_data.assert_not_awaited()


@pytest.mark.parametrize("policy", ["wait", "force"])
async def test_conflicting_operations_wait_for_lock(console, policy):
    console._async_update_data.return_value = image_state()
    await console.op_lock.acquire()
    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", policy, 10))
    await asyncio.sleep(0)
    console._async_update_data.assert_not_awaited()
    console.op_lock.release()
    assert (await task)["ready"]


async def test_waiting_operation_does_not_run_after_unload_starts(console):
    await console.op_lock.acquire()
    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 10))
    await asyncio.sleep(0)
    console.unloading = True
    console.op_lock.release()
    result = await task
    assert result["status"] == "failed" and "unloading" in result["error"]
    console._async_update_data.assert_not_awaited()


async def test_waiting_operation_does_not_run_after_stop_cancels_it(console):
    console.ensure_epoch = 0
    await console.op_lock.acquire()
    task = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 10))
    await asyncio.sleep(0)
    console.ensure_epoch += 1
    console.op_lock.release()
    result = await task
    assert result["status"] == "failed" and "cancelled" in result["error"]
    console._async_update_data.assert_not_awaited()


async def test_background_request_created_before_stop_does_not_start(console):
    request = ensure_model(console, "PS5SD", "image-id", "wait", 10, console.ensure_epoch)
    console.ensure_epoch += 1
    result = await request
    assert result["status"] == "failed" and "cancelled" in result["error"]
    console._async_update_data.assert_not_awaited()


async def test_stop_cancels_the_active_and_queued_ensure_requests(console):
    from custom_components.ps5_launcher import PS5Coordinator

    console.pending = "ensure_model"
    await console.op_lock.acquire()
    queued = asyncio.create_task(ensure_model(console, "PS5SD", "image-id", "wait", 10))
    await asyncio.sleep(0)
    stop = asyncio.create_task(PS5Coordinator._cancel_pending_start(console))
    await asyncio.sleep(0)
    assert console.cancel_ensure.is_set()
    console.op_lock.release()
    result = await queued
    await stop
    assert result["status"] == "failed" and "cancelled" in result["error"]
    console._async_update_data.assert_not_awaited()


async def test_auth_failure_does_not_switch(console):
    state = image_state()
    state["ps5sd"].authorized = False
    console._async_update_data.return_value = state
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed" and "authentication" in result["error"]
    console.ps5sd.switch_model.assert_not_called()


async def test_text_auth_failure_is_reported(console):
    console._async_update_data.return_value = text_state()
    console.client.auth_denied = True
    console.client.denied_reason = "PS5LM authentication failed"
    result = await ensure_model(console, "PS5LM", "new-model", "reject", 10)
    assert result["status"] == "failed" and "authentication failed" in result["error"]
    console.client.stop_app.assert_not_called()


async def test_auth_failure_during_discovery_is_reported(console):
    console._async_update_data.return_value = {
        "console": "ready", "app_identity": "unknown", "busy": None, "active_app": None,
        "ps5lm_denial": "PS5LM authentication failed; check the API key", "ps5sd": None,
    }
    result = await ensure_model(console, "PS5LM", "new-model", "reject", 10)
    assert result["status"] == "failed" and "authentication failed" in result["error"]


async def test_image_backend_failure_is_reported(console):
    state = image_state()
    console._async_update_data.return_value = state
    console.ps5sd.library.return_value = state["ps5sd"]
    console.ps5sd.switch_model.side_effect = PS5Error("model load failed")
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed" and result["changed"] and "model load failed" in result["error"]
    assert not console.op_lock.locked()


async def test_unexpected_error_is_returned_without_leaking_details(console):
    console._async_update_data.side_effect = RuntimeError("sensitive backend details")
    result = await ensure_model(console, "PS5SD", "image-id", "reject", 10)
    assert result["status"] == "failed" and "sensitive" not in result["error"]


async def test_wait_detects_controller_title_change(console, monkeypatch):
    async def immediate(_):
        pass
    monkeypatch.setattr("custom_components.ps5_launcher.ensure_model.asyncio.sleep", immediate)
    console._async_update_data.side_effect = [text_state(busy=True), image_state()]
    result = await ensure_model(console, "PS5SD", "other", "wait", 10)
    assert result["status"] == "failed" and "changed while waiting" in result["error"]
    console.client.start.assert_not_called()


async def test_wait_allows_unknown_title_to_become_known(console, monkeypatch):
    async def immediate(_):
        pass
    monkeypatch.setattr("custom_components.ps5_launcher.ensure_model.asyncio.sleep", immediate)
    unknown = {"console": "ready", "app_identity": "unknown", "busy": None, "active_app": None}
    console._async_update_data.side_effect = [unknown, image_state()]
    result = await ensure_model(console, "PS5SD", "image-id", "wait", 10)
    assert result["ready"] and not result["changed"]


async def test_wake_then_confirm_existing_model(console):
    console._async_update_data.side_effect = [
        {"console": "standby", "app_identity": "absent", "busy": None, "active_app": None},
        image_state(),
    ]
    result = await ensure_model(console, "PS5SD", "image-id", "reject", 10)
    assert result["ready"] and result["changed"]
    console.client.wake_and_wait.assert_called_once_with(console.cancel_ensure)
    console.client.start.assert_not_called()


async def test_wake_resumes_confirmed_suspended_target_without_launching(console):
    console.client.app_process_alive.return_value = True
    console._async_update_data.side_effect = [
        {"console": "standby", "app_identity": "absent", "busy": None, "active_app": None},
        {"console": "ready", "app_identity": "unknown", "busy": None, "active_app": None},
        image_state(),
    ]
    result = await ensure_model(console, "PS5SD", "image-id", "reject", 10)
    assert result["ready"] and result["changed"]
    args = console.client.start.call_args.args
    assert args[-1] is True and args[-2] is None


async def test_unknown_title_is_not_implicitly_replaced(console):
    console._async_update_data.return_value = {
        "console": "ready", "app_identity": "unknown", "busy": None, "active_app": None,
    }
    result = await ensure_model(console, "PS5SD", "image-id", "reject", 10)
    assert result["status"] == "failed"
    console.client.start.assert_not_called()


async def test_cancellation_keeps_lock_until_executor_finishes(console):
    started, release = asyncio.Event(), asyncio.Event()
    async def executor(func, *args):
        if func == console.ps5sd.switch_model:
            started.set()
            await release.wait()
        return func(*args)
    console.hass.async_add_executor_job = executor
    state = image_state()
    console._async_update_data.return_value = state
    console.ps5sd.library.return_value = state["ps5sd"]
    task = asyncio.create_task(ensure_model(console, "PS5SD", "other", "reject", 10))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert console.cancel_ensure.is_set() and console.op_lock.locked()
    task.cancel()
    await asyncio.sleep(0)
    assert console.op_lock.locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not console.op_lock.locked()


async def test_timeout_keeps_lock_until_blocking_switch_finishes(console):
    started, release = asyncio.Event(), asyncio.Event()
    async def executor(func, *args):
        if func == console.ps5sd.switch_model:
            started.set()
            await release.wait()
        return func(*args)
    console.hass.async_add_executor_job = executor
    state = image_state()
    console._async_update_data.return_value = state
    console.ps5sd.library.return_value = state["ps5sd"]
    task = asyncio.create_task(ensure_model(console, "PS5SD", "other", "reject", 0.02))
    await started.wait()
    await asyncio.sleep(0.04)
    assert console.cancel_ensure.is_set() and console.op_lock.locked()
    release.set()
    result = await task
    assert result["status"] == "timeout" and not console.op_lock.locked()


@pytest.mark.parametrize("mount,process,foreground", [
    ("/mnt/sandbox/download/text", 1, "source"),
    ("/mnt/sandbox/download/image", 1, "target"),
    ("/mnt/sandbox/download/other", 1, None),
    ("/mnt/sandbox/download/other", 0, "empty"),
    ("/mnt/sandbox/download/other", None, "empty"),
])
def test_launch_guard_requires_foreground_evidence(client, monkeypatch, mount, process, foreground):
    telemetry = ("ps5_exporter_collector_success{collector=\"filesystems\"} 1\n"
                 "ps5_exporter_collector_success{collector=\"processes\"} 1\n"
                 "ps5_process_instances{name=\"SceShellUI\"} 1\n"
                 f"ps5_filesystem_avail_bytes{{mountpoint=\"{mount}\"}} 1\n")
    if process is not None:
        telemetry += f'ps5_process_instances{{name="eboot.bin"}} {process}\n'
    monkeypatch.setattr(client, "_get_text", lambda _: telemetry)
    assert client.launch_foreground("text", "image") == foreground


def test_launch_guard_rejects_missing_process_telemetry(client, monkeypatch):
    monkeypatch.setattr(client, "_get_text", lambda _: (
        'ps5_exporter_collector_success{collector="filesystems"} 1\n'
        'ps5_filesystem_avail_bytes{mountpoint="/user"} 1\n'
    ))
    assert client.launch_foreground("text", "image") is None


@pytest.mark.parametrize("metrics,allowed", [
    ({"requests_active": 0, "requests_queued": 0}, True),
    ({"requests_active": 0, "requests_queued": 1}, False),
    ({"requests_active": 0}, False),
])
def test_launch_guard_rechecks_source_workload(console, metrics, allowed):
    console.client.launch_foreground.return_value = "source"
    console.client.is_ready.return_value = True
    console.client.fetch_metrics.return_value = metrics
    assert _launch_guard(console, "text", "image") is allowed


def test_launch_guard_rechecks_foreground_after_workload(console):
    console.client.launch_foreground.side_effect = ["source", None]
    console.client.is_ready.return_value = True
    console.client.fetch_metrics.return_value = {"requests_active": 0, "requests_queued": 0}
    assert not _launch_guard(console, "text", "image")


@pytest.mark.parametrize("jobs,activity,allowed", [
    ((0, 0), False, True),
    ((1, 0), False, False),
    ((0, 0), True, False),
    (None, False, False),
    ((0, 0), None, False),
])
def test_launch_guard_rechecks_image_workload(console, jobs, activity, allowed):
    from custom_components.ps5_launcher.const import PS5SD_TITLE_ID
    console.client.launch_foreground.return_value = "source"
    console.ps5sd.job_counts.return_value = jobs
    console.ps5sd.activity.return_value = activity, {}
    assert _launch_guard(console, PS5SD_TITLE_ID, "text") is allowed


async def test_busy_work_arriving_before_switch_prevents_it(console):
    before = image_state()
    console.ps5sd.library.return_value = before["ps5sd"]
    console._async_update_data.side_effect = [before, image_state(busy=True)]
    result = await ensure_model(console, "PS5SD", "other", "reject", 10)
    assert result["status"] == "failed" and "busy" in result["error"]
    console.ps5sd.switch_model.assert_not_called()


async def test_wait_for_idle_before_switch(console, monkeypatch):
    async def immediate(_):
        pass
    monkeypatch.setattr("custom_components.ps5_launcher.ensure_model.asyncio.sleep", immediate)
    before, after = image_state(), image_state("other")
    console._async_update_data.side_effect = [image_state(busy=True), before, before, after]
    console.ps5sd.library.side_effect = [before["ps5sd"], after["ps5sd"]]
    result = await ensure_model(console, "PS5SD", "other", "wait", 10)
    assert result["ready"] and result["changed"]


async def test_force_explicitly_permits_busy_switch(console):
    before, after = image_state(busy=True), image_state("other", busy=True)
    console._async_update_data.side_effect = [before, before, after]
    console.ps5sd.library.side_effect = [before["ps5sd"], after["ps5sd"]]
    result = await ensure_model(console, "PS5SD", "other", "force", 10)
    assert result["ready"] and result["changed"]


async def test_switch_app_then_verify_target(console):
    target = image_state()
    console._async_update_data.side_effect = [text_state(), target, target]
    console.ps5sd.library.side_effect = [target["ps5sd"], target["ps5sd"]]
    result = await ensure_model(console, "PS5SD", "image-id", "reject", 10)
    assert result["ready"] and result["changed"]
    assert callable(console.client.start.call_args.args[-1])
    console.ps5sd.switch_model.assert_not_called()


async def test_invalid_text_model_does_not_replace_image_app(console):
    console._async_update_data.return_value = image_state()
    result = await ensure_model(console, "PS5LM", "missing-model", "reject", 10)
    assert result["status"] == "failed" and not result["changed"]
    console.client.start.assert_not_called()


async def test_service_selects_entry_and_returns_action_response(console, monkeypatch):
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.ps5_launcher import async_setup

    monkeypatch.setattr("custom_components.ps5_launcher.intent.async_register", lambda *args: None)
    entries = [SimpleNamespace(entry_id="one", runtime_data=SimpleNamespace(coordinator=console)),
               SimpleNamespace(entry_id="two", runtime_data=SimpleNamespace(coordinator=object()))]
    hass = SimpleNamespace(services=MagicMock(), config_entries=SimpleNamespace(async_entries=lambda _: entries))
    await async_setup(hass, {})
    registered = next(call for call in hass.services.async_register.call_args_list if call.args[1] == "ensure_model")
    handler = registered.args[2]
    assert registered.kwargs["supports_response"] is SupportsResponse.OPTIONAL
    schema = registered.kwargs["schema"]
    console._async_update_data.return_value = image_state()
    data = schema({"config_entry_id": "one", "app": "PS5SD", "model_id": "image-id"})
    result = await handler(SimpleNamespace(data=data))
    assert result["status"] == "ready"
    with pytest.raises(ServiceValidationError):
        await handler(SimpleNamespace(data=schema({"app": "PS5SD", "model_id": "image-id"})))


async def test_real_service_registry_returns_action_response(console, monkeypatch, tmp_path):
    from homeassistant.core import HomeAssistant
    from custom_components.ps5_launcher import async_setup

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id="one", runtime_data=SimpleNamespace(coordinator=console))
    hass.config_entries = SimpleNamespace(async_entries=lambda _: [entry])
    monkeypatch.setattr("custom_components.ps5_launcher.intent.async_register", lambda *args: None)
    console._async_update_data.return_value = image_state()
    await async_setup(hass, {})
    response = await hass.services.async_call(
        "ps5_launcher", "ensure_model", {"app": "PS5SD", "model_id": "image-id"},
        blocking=True, return_response=True,
    )
    assert response["ready"] is True and response["changed"] is False


async def test_real_service_registry_can_start_in_background(console, monkeypatch, tmp_path):
    from homeassistant.core import HomeAssistant
    from custom_components.ps5_launcher import async_setup

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id="one", runtime_data=SimpleNamespace(coordinator=console))
    hass.config_entries = SimpleNamespace(async_entries=lambda _: [entry])
    monkeypatch.setattr("custom_components.ps5_launcher.intent.async_register", lambda *args: None)
    console._async_update_data.return_value = image_state()
    await async_setup(hass, {})
    response = await hass.services.async_call(
        "ps5_launcher", "ensure_model", {"app": "PS5SD", "model_id": "image-id", "wait": False},
        blocking=True, return_response=True,
    )
    assert response["status"] == "started"
    await hass.async_block_till_done()
    console._async_update_data.assert_awaited()
