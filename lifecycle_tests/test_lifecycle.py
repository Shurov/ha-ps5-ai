"""Full Home Assistant lifecycle with a constrained simulated console."""

from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ps5_launcher.const import DOMAIN
from custom_components.ps5_launcher.ps5client import PS5Client
from custom_components.ps5_launcher.ps5sd import PS5SDClient


@pytest.mark.parametrize("text_ready", [True, False])
async def test_setup_reload_and_unload(hass, enable_custom_integrations, text_ready):
    entry = MockConfigEntry(
        domain=DOMAIN, title="PS5", unique_id="192.0.2.10",
        data={"host": "192.0.2.10", "regist_key": "1a2b3c4d", "morning": "00112233445566778899aabbccddeeff"},
    )
    entry.add_to_hass(hass)
    def metrics(self, console_ready, app_running, scrape_console=True):
        return {"cpu_temp": 45, "fan_pct": 18.5} if scrape_console else {
            "model": "Test", "requests_active": 0, "requests_queued": 0}

    with (patch.object(PS5Client, "state", return_value="ready"),
          patch.object(PS5Client, "app_running", return_value=True),
          patch.object(PS5Client, "is_ready", return_value=text_ready),
          patch.object(PS5Client, "fleet_worker", return_value=None),
          patch.object(PS5Client, "fetch_metrics", metrics),
          patch.object(PS5Client, "list_models", return_value=["Test"]),
          patch.object(PS5SDClient, "_request", side_effect=OSError("not installed")) as image_request):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        states = hass.states.async_all()
        if text_ready:
            assert any(s.domain == "sensor" and s.state == "Test" for s in states)
        else:
            assert image_request.called
            assert entry.runtime_data.coordinator.data["app_identity"] == "unknown"
        assert any(s.domain == "select" for s in states)
        assert any(s.domain == "switch" for s in states)
        assert any(s.domain == "binary_sensor" for s in states)
        entity_ids = [item.entity_id for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
        assert entity_ids
        old = entry.runtime_data.coordinator
        hass.config_entries.async_update_entry(entry, options={"scan_interval": 60})
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.coordinator is not old
        assert entry.runtime_data.coordinator.update_interval.total_seconds() == 60
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED
        assert all((state := hass.states.get(entity_id)) is None or state.state == "unavailable"
                   for entity_id in entity_ids)
