"""Contract checks for the two built-in app backends."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ps5_launcher.backends import PS5LMBackend, PS5SDBackend
from custom_components.ps5_launcher.ps5sd import PS5SDLibrary


@pytest.fixture
def coordinator():
    async def execute(func, *args):
        return func(*args)

    client, image = MagicMock(), MagicMock()
    client.list_models.return_value = ["Text"]
    client.title_id = "text-title"
    image.library.return_value = PS5SDLibrary({"Image": "image-id"}, "image-id")
    image.activity.return_value = (False, {})
    return SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image,
        _app_state=AsyncMock(return_value=(True, True)), data={"ps5sd": image.library.return_value},
    )


async def test_probe_and_library_keep_unknown_distinct_from_confirmed(coordinator):
    text, image = PS5LMBackend(coordinator), PS5SDBackend(coordinator)
    text_probe, image_probe = await text.probe(), await image.probe()
    assert (text_probe.running, text_probe.ready) == (True, True)
    assert image_probe.running is True and image_probe.library.loaded == "image-id"
    assert await text.model_library() == {"Text": "Text"}
    assert await image.model_library() == {"Image": "image-id"}

    coordinator._app_state.return_value = (None, None)
    coordinator.ps5sd.library.return_value = None
    assert (await text.probe()).running is None
    assert (await image.probe()).running is None
    coordinator.data["ps5sd"] = PS5SDLibrary(authorized=False, error="bad key")
    assert await image.model_library() is None


async def test_workload_contract_keeps_idle_busy_and_unknown_separate(coordinator):
    text, image = PS5LMBackend(coordinator), PS5SDBackend(coordinator)
    library = coordinator.data["ps5sd"]
    assert (await text.workload({"requests_active": 0, "requests_queued": 0}, ready=True)).busy is False
    assert (await text.workload({"requests_active": 0, "requests_queued": 1}, ready=True)).busy is True
    assert (await text.workload({"requests_active": 0}, ready=True)).busy is None
    assert (await text.workload({"requests_active": 2}, ready=True)).active_count == 2
    assert (await text.workload({}, ready=True)).busy is None
    assert (await text.workload({"requests_active": 0}, ready=True, worker=True)).busy is None
    assert (await image.workload({}, library=library, jobs=(0, 0))).busy is False
    assert (await image.workload({}, library=library, jobs=(0, 1))).busy is True
    assert (await image.workload({}, library=library, jobs=(1, 0))).busy is True
    assert (await image.workload({}, library=library, jobs=None)).busy is None
    assert not image.capabilities.active_count and text.capabilities.active_count
    assert image.capabilities.in_place_switch and not text.capabilities.in_place_switch
