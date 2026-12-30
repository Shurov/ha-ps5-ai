"""PS5SD library and model switching through the Home Assistant selectors."""

from __future__ import annotations

import io
import json
import asyncio
import threading
import urllib.error
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.ps5_launcher import ActiveApp, PS5Coordinator
from custom_components.ps5_launcher.binary_sensor import PS5ActiveModelReady, PS5AppReady
from custom_components.ps5_launcher.const import PS5SD_TITLE_ID
from custom_components.ps5_launcher.ps5client import PS5Error
from custom_components.ps5_launcher.ps5sd import MODELS_PATH, PS5SDClient, PS5SDLibrary
from custom_components.ps5_launcher.select import PS5AppSelect

from .test_select import make_select, refresh


def test_library_sends_key_and_excludes_incomplete_models(monkeypatch):
    client = PS5SDClient("192.0.2.10", "1234-5678")
    payload = {
        "loaded": "flux",
        "models": [
            {"id": "flux", "name": "FLUX", "kind": "preset"},
            {"id": "moss", "name": "MOSS", "kind": "preset"},
            {"id": "incomplete", "missing": ["vae.gguf"]},
            {"id": "encoder", "part": "text encoder"},
            {"id": "unloadable", "format": {"loads": False}},
        ],
    }

    def urlopen(request, timeout):
        assert request.full_url == f"http://192.0.2.10:7860{MODELS_PATH}"
        assert request.get_header("Authorization") == "Bearer 12345678"
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    library = client.library()
    assert library.models == {"FLUX": "flux", "MOSS": "moss"}
    assert library.loaded_label == "FLUX"


def test_locked_api_still_identifies_ps5sd(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(
        client, "_request", MagicMock(side_effect=urllib.error.HTTPError("", 401, "", {}, None))
    )
    library = client.library()
    assert not library.models
    assert "API key" in library.error


def test_library_labels_survive_generated_collisions_and_missing_loaded(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    payload = {"loaded": "gone", "models": [
        {"id": "one", "name": "Same"}, {"id": "two", "name": "Same"},
        {"id": "three", "name": "Same (one)"},
        {"id": "four", "name": "Same (one) [2]"},
        {"id": "five", "name": "gone"}, {"id": "six", "name": "模型"},
        {"id": "bad", "missing": ["file"]}, {"id": "part", "kind": "part"},
        {"id": "no", "format": {"loads": False}},
    ]}
    monkeypatch.setattr(client, "_request", lambda path: payload)
    library = client.library()
    assert set(library.models.values()) == {"one", "two", "three", "four", "five", "six"}
    assert len(library.models) == 6
    assert library.models["Same (one) [3]"] == "one"
    assert library.loaded_label == "gone" and "gone" not in library.models
    assert library.models["模型"] == "six"
    payload["models"].reverse()
    assert client.library().models == library.models


async def test_qualified_id_action_survives_rename_and_distinguishes_backends():
    model = make_select([])
    coordinator = model.coordinator
    coordinator.data = {"active_app": ActiveApp("PS5SD", PS5SD_TITLE_ID, "New name"),
                        "ps5sd": PS5SDLibrary({"New name": "same"}, "same")}
    model._model_list = ["same"]
    model.async_select_option = AsyncMock()
    assert model.extra_state_attributes["model_id"] == "ps5sd:same"
    assert model.extra_state_attributes["model_ids"] == {"New name": "ps5sd:same"}
    await model.async_select_model_id("ps5sd:same")
    model.async_select_option.assert_awaited_once_with("New name")
    with pytest.raises(HomeAssistantError):
        await model.async_select_model_id("ps5lm:same")
    coordinator.data["active_app"] = ActiveApp("PS5SD", PS5SD_TITLE_ID, "missing")
    coordinator.data["ps5sd"] = PS5SDLibrary({"New name": "same"}, "missing")
    assert model.extra_state_attributes["model_id"] == "ps5sd:missing"
    assert "missing" in model.options
    with pytest.raises(HomeAssistantError):
        await model.async_select_model_id("ps5sd:missing")
    coordinator.data = {"active_app": ActiveApp("PS5LM", "PPSA99575", "same")}
    assert model.extra_state_attributes["model_id"] == "ps5lm:same"
    await model.async_select_model_id("ps5lm:same")
    model.async_select_option.assert_awaited_with("same")
    with pytest.raises(HomeAssistantError):
        await model.async_select_model_id("ps5sd:same")


@pytest.mark.parametrize(("load", "expected"), [(0, False), (0.5, True), (None, None), (-1, None), (True, None)])
def test_activity_reads_job_load(monkeypatch, load, expected):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", lambda path: {"now": {"job": load, "cpu_c": 40}})
    assert client.activity() == (expected, {"cpu_temp": 40})


async def test_workload_detection_and_exporter_gating():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.fleet_worker.return_value = None
    client.console_metrics = True
    client.fetch_metrics.side_effect = lambda ready, running, scrape: (
        {"cpu_temp": 45} if scrape else client.current_metrics
    )
    client.current_metrics = {"requests_active": 1, "requests_queued": 0}
    image = MagicMock()
    image.library.return_value = None
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image,
        _app_state=AsyncMock(return_value=(True, True)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, launching_ps5sd=False,
    )

    async def poll():
        client.fetch_metrics.reset_mock()
        coordinator.data = await PS5Coordinator._async_update_data(coordinator)
        return coordinator.data

    data = await poll()
    assert data["observed_at"].utcoffset().total_seconds() == 0
    assert data["console_scrape_attempted_at"] is None
    assert data["busy"] is True and data["metrics"]["active_job_count"] == 1
    assert data["metrics"]["job_queue_count"] == 0
    client.fetch_metrics.assert_called_once_with(True, True, False)
    client.current_metrics = {}
    assert (await poll())["busy"] is None
    client.fetch_metrics.assert_called_once_with(True, True, False)
    client.current_metrics = {"requests_active": 0, "requests_queued": 0}
    assert (await poll())["busy"] is False
    assert coordinator.data["console_scrape_attempted_at"] is not None
    assert client.fetch_metrics.call_args_list[-1].args == (True, False, True)

    image.library.return_value = PS5SDLibrary({"FLUX": "flux"}, "flux")
    image.job_counts.return_value = (0, 0)
    coordinator._app_state.return_value = (False, False)
    coordinator._console_at = None
    image.activity.return_value = (True, {})
    assert (await poll())["busy"] is True  # synchronous job, empty async queue
    client.fetch_metrics.assert_called_once_with(True, False, False)
    image.activity.return_value = (False, {})
    image.job_counts.return_value = (0, 1)
    assert (await poll())["busy"] is True
    image.job_counts.return_value = None
    assert (await poll())["busy"] is None
    image.library.return_value = PS5SDLibrary(authorized=False, error="bad key")
    image.activity.reset_mock()
    assert (await poll())["busy"] is None
    image.activity.assert_not_called()
    client.fetch_metrics.assert_called_once_with(True, False, False)


def test_model_switch_waits_for_loaded_id(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    request = MagicMock(side_effect=[
        {},
        {"active": "moss", "loaded": "", "switching": True, "models": []},
        {"loaded": "moss", "models": []},
    ])
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.time.sleep", lambda _: None)
    client.switch_model("moss")
    assert request.call_args_list[0].args == (f"{MODELS_PATH}/active", {"id": "moss"})
    assert request.call_count == 3


def test_model_switch_reports_load_failure(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", MagicMock(side_effect=[
        {}, {"models": [], "load_error": {"id": "moss", "message": "Out of memory"}}
    ]))
    with pytest.raises(PS5Error, match="Out of memory"):
        client.switch_model("moss")


def test_model_switch_cancellation_wins_over_confirmation(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    cancel = threading.Event()
    monkeypatch.setattr(client, "_request", lambda *args: {})

    def poll():
        cancel.set()
        return PS5SDLibrary(loaded="moss")

    monkeypatch.setattr(client, "library", poll)
    with pytest.raises(PS5Error, match="backend may still be loading"):
        client.switch_model("moss", cancel)


def test_model_switch_disappearance_times_out_and_next_switch_succeeds(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", lambda *args: {})
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.SWITCH_TIMEOUT", 0)
    with pytest.raises(PS5Error, match="did not confirm"):
        client.switch_model("moss", threading.Event())
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.SWITCH_TIMEOUT", 10)
    monkeypatch.setattr(client, "library", lambda: PS5SDLibrary(loaded="moss"))
    client.switch_model("moss", threading.Event())


async def test_stop_cancels_long_switch_and_next_operation_succeeds():
    model = make_select([])
    coordinator = model.coordinator
    coordinator.data = {"active_app": ActiveApp("PS5SD", PS5SD_TITLE_ID, "FLUX"),
                        "ps5sd": PS5SDLibrary({"MOSS": "moss"}, "flux")}
    coordinator.op_lock = asyncio.Lock()
    coordinator.cancel_model_switch = threading.Event()
    coordinator.pending = None
    coordinator.async_request_refresh = AsyncMock()
    coordinator.ps5sd_events.stop = AsyncMock()
    coordinator._operation = PS5Coordinator._operation.__get__(coordinator)
    coordinator._cancel_pending_start = PS5Coordinator._cancel_pending_start.__get__(coordinator)
    coordinator.ps5sd.ready_url = "http://example.test"
    entered = threading.Event()

    def switch(model_id, cancel):
        entered.set()
        cancel.wait(10)
        raise PS5Error("Stopped waiting; backend may still be loading")

    coordinator.ps5sd.switch_model = switch
    model.hass.async_add_executor_job = lambda func, *args: asyncio.to_thread(func, *args)
    coordinator.hass = model.hass
    task = asyncio.create_task(model.async_select_option("MOSS"))
    assert await asyncio.to_thread(entered.wait, 2)
    await PS5Coordinator.async_stop_active_app(coordinator)
    with pytest.raises(HomeAssistantError, match="backend may still be loading"):
        await task
    coordinator.client.stop_active_app.assert_called_once_with("http://example.test")
    assert coordinator.pending is None and not coordinator.op_lock.locked()
    await coordinator._operation("next", "Next", AsyncMock())


async def test_app_selector_uses_the_existing_launcher_for_both_titles():
    model = make_select([])
    coordinator = model.coordinator
    coordinator.async_app_on = AsyncMock()
    coordinator.ps5sd = PS5SDClient("192.0.2.10")
    app = PS5AppSelect(coordinator)
    await app.async_select_option("PS5SD")
    coordinator.async_app_on.assert_awaited_once_with(PS5SD_TITLE_ID, coordinator.ps5sd.ready_url)
    coordinator.async_app_on.reset_mock()
    await app.async_select_option("PS5LM")
    coordinator.async_app_on.assert_awaited_once_with()


async def test_dropdown_follows_external_app_changes_and_routes_model_switch():
    model = make_select([["Ornith"], ["Qwen"]])
    coordinator = model.coordinator
    app = PS5AppSelect(coordinator)
    coordinator.app_is_on.return_value = True
    coordinator.data = {"active_app": ActiveApp("PS5LM", "PPSA99575", "Ornith")}
    await refresh(model)
    assert app.current_option == "PS5LM"
    assert model.options == ["Ornith"]
    assert model.current_option == "Ornith"

    coordinator.data["ps5sd"] = PS5SDLibrary({"FLUX": "flux", "MOSS": "moss"}, "flux")
    coordinator.data["active_app"] = ActiveApp("PS5SD", PS5SD_TITLE_ID, "FLUX")
    await refresh(model)
    assert app.current_option == "PS5SD"
    assert model.options == ["FLUX", "MOSS"]
    assert model.current_option == "FLUX"
    assert coordinator.client.list_models.call_count == 1

    async def run_operation(name, first_step, work, **kwargs):
        await work()

    coordinator._operation = run_operation
    await model.async_select_option("MOSS")
    coordinator.ps5sd.switch_model.assert_called_once_with("moss", coordinator.cancel_model_switch)
    coordinator.client.upload_file.assert_not_called()

    coordinator.data = {"active_app": ActiveApp("PS5LM", "PPSA99575", "Qwen")}
    await refresh(model)
    assert app.current_option == "PS5LM"
    assert model.options == ["Qwen"]
    assert model.current_option == "Qwen"


async def test_coordinator_prefers_ps5sd_to_a_stale_ps5lm_sandbox():
    async def execute(func, *args):
        return func(*args)

    image = PS5SDLibrary({"FLUX": "flux"}, "flux")
    client = MagicMock()
    client.state.return_value = "ready"
    client.fetch_metrics.return_value = {}
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client,
        _app_state=AsyncMock(return_value=(True, False)), ps5sd=SimpleNamespace(library=lambda: image, job_counts=lambda: (0, 0), activity=lambda: (False, {})),
        data=None, _console_last={}, _console_at=None, console_interval=120, _model_last={}, pending=None, switching_to=None,
    )
    result = await PS5Coordinator._async_update_data(coordinator)
    assert result["ps5sd"] == image
    assert result["app_running"] is False
    assert result["app_ready"] is None
    client.fleet_worker.assert_not_called()


async def test_stream_activity_gates_exporter_and_title_change_closes_stream():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.console_metrics = True
    client.fetch_metrics.return_value = {}
    image = MagicMock()
    image.library.return_value = PS5SDLibrary({"FLUX": "flux"}, "flux")
    image.job_counts.return_value = (0, 0)
    image.activity.return_value = (False, {})
    stream = MagicMock()
    stream.fresh_progress.return_value = {"step": 1, "steps": 4}
    stream.jobs = None
    stream.task = object()
    stream.stop = AsyncMock()
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image,
        ps5sd_events=stream, _events_enabled=True, unloading=False,
        _app_state=AsyncMock(return_value=(True, False)), data=None,
        _console_last={}, _console_at=None, console_interval=120, _model_last={},
        pending=None, switching_to=None, launching_ps5sd=False,
    )
    coordinator.data = await PS5Coordinator._async_update_data(coordinator)
    assert coordinator.data["busy"] is True
    assert coordinator.data["metrics"]["ps5sd_phase_progress"] == 25
    client.fetch_metrics.assert_called_once_with(True, False, False)
    stream.start.assert_called_once()
    image.library.return_value = None
    client.app_running.return_value = True
    client.is_ready.return_value = True
    await PS5Coordinator._async_update_data(coordinator)
    stream.stop.assert_awaited_once()


async def test_identity_survives_timeouts_only_as_stale_and_recovers():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.console_metrics = False
    client.fetch_metrics.return_value = {}
    client.app_process_alive.return_value = None  # exporter unavailable
    image = PS5SDLibrary({"FLUX": "flux"}, "flux")
    image_client = MagicMock()
    image_client.library.return_value = image
    image_client.job_counts.return_value = (0, 0)
    image_client.activity.return_value = (False, {})
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image_client,
        _app_state=AsyncMock(return_value=(True, False)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, failure=None, launching_ps5sd=False,
    )

    async def poll():
        coordinator.data = await PS5Coordinator._async_update_data(coordinator)
        return coordinator.data

    assert (await poll())["active_app"].name == "PS5SD"
    image_client.library.return_value = None
    for _ in range(2):
        data = await poll()
        assert data["app_identity"] == "unknown"
        assert data["active_app"] is None
        assert data["last_confirmed_app"] == "PS5SD"
        assert data["app_running"] is None
        assert PS5Coordinator.status.fget(coordinator) == "Active app unknown"

    selector = make_select([])
    selector.coordinator.data = data
    selector._model_list = ["Qwen"]
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await selector.async_select_option("Qwen")
    selector.coordinator.client.upload_file.assert_not_called()
    assert PS5AppSelect(selector.coordinator).current_option is None

    image_client.library.return_value = image
    assert (await poll())["active_app"].name == "PS5SD"
    client.state.return_value = "standby"
    data = await poll()
    assert data["app_identity"] == "absent" and data["last_confirmed_app"] is None


async def test_uncertain_title_does_not_probe_exporter():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.console_metrics = True
    client.fetch_metrics.return_value = {}
    image_client = MagicMock()
    image_client.library.return_value = None
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image_client,
        _app_state=AsyncMock(return_value=(True, False)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, launching_ps5sd=False,
    )
    data = await PS5Coordinator._async_update_data(coordinator)
    assert data["app_identity"] == "unknown" and data["active_app"] is None
    assert data["busy"] is None
    client.app_process_alive.assert_not_called()
    assert all(call.args[0:3] != (True, False, True) for call in client.fetch_metrics.call_args_list)
    selector = make_select([])
    selector.coordinator.data = data
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await selector.async_select_option("Qwen")
    selector.coordinator.client.upload_file.assert_not_called()


def test_ps5sd_launch_does_not_wait_for_a_configured_ps5lm_fleet_worker(monkeypatch):
    from custom_components.ps5_launcher.ps5client import PS5Client

    client = PS5Client("192.0.2.10", "aabb", "00" * 16, "PPSA99575")
    monkeypatch.setattr(client, "app_started", MagicMock(return_value=True))
    monkeypatch.setattr(client, "fleet_worker", MagicMock(side_effect=AssertionError("unexpected PS5LM check")))
    ready = PS5SDClient("192.0.2.10").ready_url
    monkeypatch.setattr(client, "_http", MagicMock(return_value=200))
    client.start(PS5SD_TITLE_ID, ready)
    client.app_started.assert_called_once_with(PS5SD_TITLE_ID)
    client._http.assert_called_once_with(ready)


async def test_off_option_is_selected_when_no_ai_title_runs():
    coordinator = make_select([]).coordinator
    coordinator.app_is_on.return_value = False
    coordinator.async_stop_active_app = AsyncMock()
    app = PS5AppSelect(coordinator)
    assert app.options == ["Off", "PS5LM", "PS5SD"]
    assert app.current_option == "Off"
    await app.async_select_option("Off")
    coordinator.async_stop_active_app.assert_awaited_once_with()


@pytest.mark.parametrize("title", ["PS5LM", "PS5SD", "game", "standby"])
def test_stop_active_app_closes_only_a_running_ai_title(client, monkeypatch, title):
    ps5sd_url = PS5SDClient(client.host).ready_url
    monkeypatch.setattr(client, "state", lambda: "standby" if title == "standby" else "ready")
    monkeypatch.setattr(client, "is_ready", lambda: title == "PS5LM")
    monkeypatch.setattr(client, "app_process_alive", lambda title_id, **kwargs: (
        title == "PS5LM" if title_id == client.title_id else title == "PS5SD"
    ))
    monkeypatch.setattr(client, "websrv_up", lambda: True)
    request = MagicMock(return_value=200 if title == "PS5SD" else None)
    close = MagicMock()
    monkeypatch.setattr(client, "_http", request)
    monkeypatch.setattr(client, "_close_title", close)
    client.stop_active_app(ps5sd_url)
    if title in ("PS5LM", "PS5SD"):
        assert close.call_args.args[0] == title
    else:
        close.assert_not_called()


def test_stop_active_app_can_close_ps5sd_while_its_api_is_loading(client, monkeypatch):
    ps5sd_url = PS5SDClient(client.host).ready_url
    monkeypatch.setattr(client, "state", lambda: "ready")
    monkeypatch.setattr(client, "_http", lambda url: None)
    monkeypatch.setattr(client, "websrv_up", lambda: True)
    mounted = MagicMock(side_effect=lambda title_id, **kwargs: title_id == PS5SD_TITLE_ID)
    close = MagicMock()
    monkeypatch.setattr(client, "app_process_alive", mounted)
    monkeypatch.setattr(client, "_close_title", close)
    client.stop_active_app(ps5sd_url)
    assert mounted.call_count == 3
    assert close.call_args.args[0] == "PS5SD"


def test_job_counts_include_only_queued_and_generating_jobs(monkeypatch):
    ps5sd = PS5SDClient("192.0.2.10")
    request = MagicMock(return_value={"jobs": [
        {"status": "queued", "prompt": "not picked up by telemetry"},
        {"status": "generating"}, {"status": "queued"}, {"status": "completed"},
    ]})
    monkeypatch.setattr(ps5sd, "_request", request)
    assert ps5sd.job_counts() == (2, 1)
    request.assert_called_once_with("/ps5sd/v1/jobs")
    request.return_value = {"jobs": []}
    assert ps5sd.job_counts() == (0, 0)
    request.return_value = {}
    assert ps5sd.job_counts() is None
    request.side_effect = urllib.error.HTTPError("", 401, "", {}, None)
    assert ps5sd.job_counts() is None


def test_console_metrics_convert_fan_duty_and_preserve_missing_values(monkeypatch):
    ps5sd = PS5SDClient("192.0.2.10")
    request = MagicMock(return_value={
        "now": {"cpu_c": None, "soc_c": 51.2, "fan": 0.235, "watts": 62.7, "job": 1},
        "fan_control": {"mode": "balanced"},
    })
    monkeypatch.setattr(ps5sd, "_request", request)
    assert ps5sd.console_metrics() == {
        "soc_temp_max": 51.2, "fan_pct": 23.5, "fan_mode": "balanced",
    }
    request.assert_called_once_with("/ps5sd/v1/app/console")


async def test_shared_sensors_follow_text_image_off_and_back_without_stale_readings():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.fleet_worker.return_value = None
    client.console_metrics = True
    client.fetch_metrics.return_value = {
        "model": "Ornith", "requests_active": 0.0, "requests_queued": 0.0, "tokens_generated": 50.0,
        "app_memory": 1000, "cpu_temp": 48.0, "uptime_s": 100,
    }
    image = PS5SDLibrary({"FLUX": "flux", "MOSS": "moss"}, "flux", active="flux", family="FLUX.3 Klein")
    image_client = MagicMock()
    image_client.library.return_value = image
    image_client.job_counts.return_value = (2, 1)
    image_client.activity.return_value = (True, {"cpu_temp": 42.0, "soc_temp_max": 50.0, "fan_mode": "quiet"})
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image_client,
        _app_state=AsyncMock(return_value=(True, True)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, failure=None, launching_ps5sd=False,
    )

    async def poll():
        coordinator.data = await PS5Coordinator._async_update_data(coordinator)
        return coordinator.data

    data = await poll()
    assert data["active_app"].name == "PS5LM"
    assert data["metrics"]["model"] == "Ornith"
    assert data["metrics"]["job_queue_count"] == 0
    assert PS5AppReady.is_on.fget(SimpleNamespace(coordinator=coordinator))

    client.fetch_metrics.return_value["requests_queued"] = 3.0
    data = await poll()
    assert data["busy"] is True and data["metrics"]["job_queue_count"] == 3

    coordinator._app_state.return_value = True, False  # stale PS5LM sandbox during app switch
    coordinator._console_at = None
    coordinator.pending = "app_on"
    coordinator.launching_ps5sd = True
    client.fetch_metrics.return_value = {"cpu_temp": 49.0, "uptime_s": 110, "soc_power_w": 55.0}
    data = await poll()
    assert data["active_app"].name == "PS5SD"
    assert data["active_app"].model_family == "FLUX.3 Klein"
    assert data["metrics"]["model"] == "FLUX"
    assert data["metrics"]["job_queue_count"] == 2  # excludes the generating job
    assert data["metrics"]["cpu_temp"] == 42.0
    assert data["metrics"]["uptime_s"] == 100
    assert "tokens_generated" not in data["metrics"]
    assert "requests_queued" not in data["metrics"]
    assert "app_memory" not in data["metrics"]
    assert coordinator._model_last == {}
    assert PS5ActiveModelReady.is_on.fget(SimpleNamespace(coordinator=coordinator))
    assert not PS5AppReady.is_on.fget(SimpleNamespace(coordinator=coordinator))

    coordinator.pending = None
    image_client.library.return_value = replace(image, loaded=None, active="moss", switching=True)
    coordinator._app_state.reset_mock()
    data = await poll()
    coordinator._app_state.assert_not_awaited()
    assert "model" not in data["metrics"]
    assert not data["active_app"].model_ready
    assert data["active_app"].loading_model == "MOSS"
    assert PS5Coordinator.status.fget(coordinator) == "PS5SD loading MOSS"

    image_client.library.return_value = replace(image, active="moss", error="Out of memory")
    image_client.job_counts.return_value = None
    data = await poll()
    assert data["active_app"].model == "FLUX"
    assert data["active_app"].model_ready  # PS5SD returned to the previous model
    assert "job_queue_count" not in data["metrics"]
    assert PS5Coordinator.status.fget(coordinator) == "PS5SD: Out of memory"

    image_client.library.return_value = None
    coordinator._app_state.return_value = False, None
    data = await poll()
    assert data["active_app"] is None
    assert data["app_identity"] == "unknown"
    assert data["last_confirmed_app"] == "PS5SD"
    assert "model" not in data["metrics"] and "job_queue_count" not in data["metrics"]
    assert "fan_mode" not in data["metrics"]
    assert data["metrics"]["cpu_temp"] == 42.0

    coordinator._app_state.return_value = True, True
    client.fetch_metrics.return_value = {"model": "Qwen", "requests_queued": 0.0}
    data = await poll()
    assert data["active_app"].name == "PS5LM"
    assert data["metrics"]["model"] == "Qwen"
    assert data["metrics"]["job_queue_count"] == 0

    client.state.return_value = "standby"
    data = await poll()
    assert data["console_reachable"] is True
    assert data["app_identity"] == "absent" and data["active_app"] is None
    assert data["last_confirmed_app"] is None
    client.state.return_value = None
    data = await poll()
    assert data["console_reachable"] is None and data["app_identity"] == "unknown"


@pytest.mark.parametrize("override", [None, "", "http://example.test/ready"])
async def test_ps5sd_action_defaults_to_its_own_readiness_endpoint(override):
    async def execute(func, *args):
        return func(*args)

    async def operation(name, step, work, **kwargs):
        await work()

    coordinator = SimpleNamespace(
        client=MagicMock(), ps5sd=PS5SDClient("192.0.2.10"),
        op_lock=MagicMock(), cancel_start=MagicMock(), _operation=operation,
        hass=SimpleNamespace(async_add_executor_job=execute), _progress=MagicMock(),
    )
    await PS5Coordinator.async_app_on(coordinator, PS5SD_TITLE_ID, override)
    url = coordinator.ps5sd.ready_url if override is None else override
    coordinator.client.start.assert_called_once_with(PS5SD_TITLE_ID, url, coordinator._progress, coordinator.cancel_start)


@pytest.mark.parametrize(("code", "delay"), [(401, 300), (403, 300), (429, 13)])
def test_library_auth_errors_back_off_using_a_keyless_probe(monkeypatch, code, delay):
    client = PS5SDClient("192.0.2.10", "bad-key")
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.time.monotonic", clock)
    request = MagicMock(side_effect=[
        urllib.error.HTTPError("", code, "", {"Retry-After": "13"}, None),
        {"required": True, "authenticated": False},
        {"models": []},
    ])
    monkeypatch.setattr(client, "_request", request)
    assert not client.library().authorized
    clock.return_value += delay - 1
    assert not client.library().authorized
    request.assert_called_with("/ps5sd/v1/auth", authenticated=False)
    clock.return_value += 1
    assert client.library().authorized
    request.assert_called_with(MODELS_PATH)

@pytest.mark.parametrize(("library", "message"), [
    (PS5SDLibrary(authorized=False, error="Check API key"), "API key"),
    (PS5SDLibrary(standby=True), "standby"),
    (PS5SDLibrary(error="out of memory"), "out of memory"),
])
def test_model_wait_reports_specific_failure(monkeypatch, library, message):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "library", lambda: library)
    with pytest.raises(PS5Error, match=message):
        client.wait_for_model(threading.Event())


def test_model_wait_requires_loaded_authenticated_model(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    answers = iter([PS5SDLibrary(switching=True), PS5SDLibrary(loaded="flux")])
    monkeypatch.setattr(client, "library", lambda: next(answers))
    cancel = MagicMock()
    cancel.is_set.return_value = False
    cancel.wait.return_value = False
    client.wait_for_model(cancel)
    cancel.wait.assert_called_once()


def test_model_wait_times_out_when_unreachable(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "library", lambda: None)
    with pytest.raises(PS5Error, match="timeout"):
        client.wait_for_model(threading.Event(), timeout=0)

async def test_model_wait_runs_after_ps5sd_service_start():
    async def execute(func, *args):
        return func(*args)
    async def operation(name, step, work, **kwargs):
        await work()
    client = MagicMock()
    ps5sd = MagicMock(ready_url="http://ps5:7860/ps5sd/v1/auth")
    coordinator = SimpleNamespace(client=client, ps5sd=ps5sd, op_lock=MagicMock(),
                                  cancel_start=MagicMock(), _operation=operation,
                                  hass=SimpleNamespace(async_add_executor_job=execute), _progress=MagicMock())
    await PS5Coordinator.async_app_on(coordinator, PS5SD_TITLE_ID, None, "model")
    client.start.assert_called_once_with(PS5SD_TITLE_ID, ps5sd.ready_url, coordinator._progress, coordinator.cancel_start)
    ps5sd.wait_for_model.assert_called_once_with(coordinator.cancel_start)


async def test_model_wait_rejects_fleet_worker():
    async def execute(func, *args):
        return func(*args)
    async def operation(name, step, work, **kwargs):
        await work()
    client = MagicMock()
    client.fleet_worker.return_value = "192.0.2.10:50052"
    coordinator = SimpleNamespace(client=client, ps5sd=MagicMock(), op_lock=MagicMock(),
                                  cancel_start=MagicMock(), _operation=operation,
                                  hass=SimpleNamespace(async_add_executor_job=execute), _progress=MagicMock())
    with pytest.raises(PS5Error, match="fleet workers"):
        await PS5Coordinator.async_app_on(coordinator, None, None, "model")

@pytest.mark.parametrize(("host", "base", "expected"), [
    ("2001:db8::1", "", "http://[2001:db8::1]:7860"),
    ("192.0.2.10", "https://proxy.example/ps5/", "https://proxy.example/ps5"),
])
def test_ps5sd_base_url(host, base, expected, monkeypatch):
    client = PS5SDClient(host, "secret", base)
    assert client.base_url == expected
    assert client.ready_url == expected + "/ps5sd/v1/auth"
    def urlopen(request, timeout):
        assert request.full_url == expected + MODELS_PATH
        assert request.get_header("Authorization") == "Bearer secret"
        return io.BytesIO(b'{"models": []}')
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert client.library().authorized


@pytest.mark.parametrize("url", ["ftp://host", "https://user:pass@host", "http://host/?x=1", "http://host/#x", "http://host:99999"])
def test_ps5sd_base_url_rejects_invalid_urls(url):
    with pytest.raises(ValueError):
        PS5SDClient("192.0.2.10", base_url=url)

async def test_ps5lm_model_wait_rejects_public_health_with_invalid_key():
    async def execute(func, *args):
        return func(*args)
    async def operation(name, step, work, **kwargs):
        await work()
    client = MagicMock()
    client.fleet_worker.return_value = None
    client.loaded_model.return_value = None
    client.auth_denied = True
    client.denied_reason = "PS5LM authentication failed; check the API key"
    coordinator = SimpleNamespace(client=client, ps5sd=MagicMock(), op_lock=MagicMock(),
                                  cancel_start=MagicMock(), _operation=operation,
                                  hass=SimpleNamespace(async_add_executor_job=execute), _progress=MagicMock())
    with pytest.raises(PS5Error, match="authentication failed"):
        await PS5Coordinator.async_app_on(coordinator, None, None, "model")
    client.loaded_model.assert_called_once()

async def test_polling_auth_denial_preserves_reason_without_exporter():
    async def execute(func, *args):
        return func(*args)
    client = MagicMock()
    client.state.return_value = "ready"
    client.console_metrics = True
    client.denied_reason = "PS5LM authentication failed; check the API key"
    client.fetch_metrics.return_value = {}
    image = MagicMock()
    image.library.return_value = None
    coordinator = SimpleNamespace(hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image,
                                  _app_state=AsyncMock(return_value=(True, False)), data=None,
                                  _console_last={}, _console_at=None, console_interval=120, _model_last={},
                                  pending=None, switching_to=None, launching_ps5sd=False, failure=None)
    coordinator.data = await PS5Coordinator._async_update_data(coordinator)
    assert coordinator.data["app_identity"] == "unknown"
    assert PS5Coordinator.status.fget(coordinator) == client.denied_reason
    client.app_process_alive.assert_not_called()
    client.fetch_metrics.assert_called_once_with(True, False, False)

async def test_console_telemetry_retention_and_reset_on_standby():
    """Skipped scrapes keep prior values; standby clears them and their scrape time."""
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.fleet_worker.return_value = None
    client.console_metrics = True
    client.fetch_metrics.side_effect = lambda ready, running, scrape: (
        {"cpu_temp": 45} if scrape else {"requests_active": 0, "requests_queued": 0}
    )
    image = MagicMock()
    image.library.return_value = None
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image,
        _app_state=AsyncMock(return_value=(True, True)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, launching_ps5sd=False,
    )
    coordinator.data = await PS5Coordinator._async_update_data(coordinator)
    observed = coordinator.data["console_scrape_attempted_at"]
    assert observed is not None and coordinator.data["metrics"]["cpu_temp"] == 45
    client.fetch_metrics.side_effect = lambda ready, running, scrape: {"requests_active": 1}
    coordinator.data = await PS5Coordinator._async_update_data(coordinator)
    assert coordinator.data["console_scrape_attempted_at"] == observed
    assert coordinator.data["metrics"]["cpu_temp"] == 45
    client.state.return_value = "standby"
    coordinator.data = await PS5Coordinator._async_update_data(coordinator)
    assert coordinator.data["console_scrape_attempted_at"] is None
    assert "cpu_temp" not in coordinator.data["metrics"]
