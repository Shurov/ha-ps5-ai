"""Select entity for choosing which model to load on the PS5."""

from __future__ import annotations

import asyncio
from typing import Any
import voluptuous as vol

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import _LOGGER, PS5ConfigEntry, PS5Coordinator
from .const import PS5SD_TITLE_ID
from .entity import PS5Entity
from .ps5client import ARGS_DIR, ARGS_NAME, PS5Error
from .ps5sd import PS5SDLibrary


async def async_setup_entry(hass: HomeAssistant, entry: PS5ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    entity_platform.async_get_current_platform().async_register_entity_service(
        "select_model_id", {vol.Required("model_id"): cv.string}, "async_select_model_id"
    )
    async_add_entities([PS5AppSelect(coordinator), PS5ModelSelect(coordinator)])


class PS5AppSelect(PS5Entity, SelectEntity):
    """Launch a supported AI title and show which one is running."""

    _attr_icon = "mdi:application"
    _attr_options = ["Off", "PS5LM", "PS5SD"]

    def __init__(self, coordinator: PS5Coordinator) -> None:
        super().__init__(coordinator, "app_select", "App")

    @property
    def current_option(self) -> str | None:
        data = self.coordinator.data or {}
        active = data.get("active_app")
        if data.get("app_identity") == "unknown":
            return None
        return active.name if active is not None else "Off"

    async def async_select_option(self, option: str) -> None:
        if option == "Off":
            await self.coordinator.async_stop_active_app()
        elif option == "PS5LM":
            await self.coordinator.async_app_on()
        elif option == "PS5SD":
            await self.coordinator.async_app_on(PS5SD_TITLE_ID, self.coordinator.ps5sd.ready_url)
        else:
            raise HomeAssistantError(f"Unknown PS5 app: {option}")


class PS5ModelSelect(PS5Entity, SelectEntity):
    """Select entity for choosing the model to load."""

    _attr_icon = "mdi:brain"

    def __init__(self, coordinator: PS5Coordinator) -> None:
        super().__init__(coordinator, "model_select", "Model")
        self._model_list: list[str] = []
        self._loading = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._maybe_load_models()

    def _handle_coordinator_update(self) -> None:
        self._maybe_load_models()
        super()._handle_coordinator_update()

    def _maybe_load_models(self) -> None:
        """Re-read the model folder on every coordinator update while the console is on, so an upload shows up within
        one scan interval. The listing is one small request to websrv, run in the executor."""
        if self._loading or self._image_library is not None or not self.coordinator.console_is_on():
            return
        self._loading = True
        self.hass.async_create_task(self._async_load_models())

    async def _async_load_models(self) -> None:
        try:
            models = await self.hass.async_add_executor_job(self.coordinator.client.list_models)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not list the models on the console")
            models = []
        finally:
            self._loading = False
        # [] means websrv did not answer (a real folder is never empty here): keep the list we have.
        if models and models != self._model_list:
            self._model_list = models
            self.async_write_ha_state()

    @property
    def _image_library(self) -> PS5SDLibrary | None:
        return (self.coordinator.data or {}).get("ps5sd")

    @property
    def available(self) -> bool:
        data = self.coordinator.data or {}
        active = data.get("active_app")
        image = data.get("ps5sd")
        return bool(super().available and active and data.get("app_identity") != "unknown"
                    and (active.name == "PS5LM" or (image and image.authorized and not image.switching)))

    @property
    def options(self) -> list[str]:
        image = self._image_library
        models = list(image.models) if image is not None else self._model_list
        current = self.current_option
        if current and current not in models:  # a model that is loaded but no longer in the library
            return sorted([current, *models], key=str.lower)
        return models

    @property
    def current_option(self) -> str | None:
        """The model the active app reports as loaded."""
        active = (self.coordinator.data or {}).get("active_app")
        return active.model if active is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra attributes for the entity."""
        attrs = {"status": self.coordinator.status}
        if self.options:
            attrs["available_models"] = self.options
        data = self.coordinator.data or {}
        active = data.get("active_app") if data.get("app_identity") != "unknown" else None
        if active and active.name == "PS5SD" and (image := self._image_library) is not None:
            attrs["model_id"] = f"ps5sd:{image.loaded}" if active.model and image.loaded else None
            attrs["model_ids"] = {label: f"ps5sd:{model_id}" for label, model_id in image.models.items()}
        elif active and active.name == "PS5LM":
            attrs["model_id"] = f"ps5lm:{active.model}" if active.model else None
            attrs["model_ids"] = {label: f"ps5lm:{label}" for label in self._model_list}
        return attrs

    async def async_select_model_id(self, model_id: str) -> None:
        """Select a model by backend and stable backend ID, independent of its label."""
        data = self.coordinator.data or {}
        active = data.get("active_app") if data.get("app_identity") != "unknown" else None
        backend, separator, identifier = model_id.partition(":")
        if not separator or not identifier or not active or backend != active.name.lower():
            raise HomeAssistantError("Model ID must identify a model on the confirmed active backend")
        if backend == "ps5sd" and (image := self._image_library) is not None:
            label = next((label for label, value in image.models.items() if value == identifier), None)
        elif backend == "ps5lm":
            label = identifier if identifier in self._model_list else None
        else:
            label = None
        if label is None:
            raise HomeAssistantError(f"{model_id} is not a loadable model")
        await self.async_select_option(label)

    async def async_select_option(self, option: str) -> None:
        """Switch a model through the API of the active app."""
        data = self.coordinator.data or {}
        active = data.get("active_app")
        if data.get("app_identity") == "unknown" or active is None:
            raise HomeAssistantError("The active app is not confirmed; try again after it is detected")
        if (image := self._image_library) is None:
            if active.name != "PS5LM":
                raise HomeAssistantError("PS5SD model information is unavailable")
            await self._async_select_llm(option)
            return
        if active.name != "PS5SD" or not image.authorized:
            raise HomeAssistantError("PS5SD model information is unavailable or unauthorized")
        if image.switching:
            raise HomeAssistantError("PS5SD is already loading a model")
        if option not in image.models:
            raise HomeAssistantError(f"{option} is not a loadable PS5SD model")
        async def switch_image() -> None:
            cancel = self.coordinator.cancel_model_switch
            cancel.clear()
            task = asyncio.ensure_future(self.hass.async_add_executor_job(
                self.coordinator.ps5sd.switch_model, image.models[option], cancel
            ))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancel.set()
                try:
                    await asyncio.shield(task)
                except PS5Error:
                    pass
                raise

        await self.coordinator._operation("ps5sd model switch", f"Switching PS5SD to {option}", switch_image,
                                          target_title=PS5SD_TITLE_ID, target_model=option)

    async def _async_select_llm(self, option: str) -> None:
        """Switch PS5LM to `option` (a model name without .gguf).

        app-args.txt is the command line PS5LM reads when it starts, so the switch writes it and restarts the app:
        the model cannot be swapped in place, because unloading leaves most of its memory held.
        """
        if option not in self._model_list:
            raise HomeAssistantError(f"{option} is not one of the models on the console")
        if not self.coordinator.console_is_on():
            raise HomeAssistantError("The console is off or unreachable")

        client = self.coordinator.client
        # A fleet worker serves no model of its own, so there is nothing to switch: writing app-args.txt and restarting
        # would only report a start that loads nothing.
        if await self.hass.async_add_executor_job(client.fleet_worker, True) is not None:
            raise HomeAssistantError(
                "PS5LM is set up as a fleet worker (fleet-worker.txt on the console), so it serves no model of its own. "
                "Delete that file and restart PS5LM to choose a model here."
            )
        file_name = f"{option}.gguf"

        async def switch() -> None:
            # Named here so the Model sensor and this dropdown show what is loading, not what was unloaded.
            self.coordinator.switching_to = option
            text = await self.hass.async_add_executor_job(client.build_app_args_for_model, file_name, None)
            if not text:
                raise HomeAssistantError(f"Could not build the arguments for {option}")
            # Written through the file manager, which answers whether or not PS5LM is running.
            try:
                await self.hass.async_add_executor_job(client.upload_file, ARGS_DIR, ARGS_NAME, text)
            except PS5Error as err:
                raise HomeAssistantError(f"Could not write {ARGS_NAME} on the console: {err}") from err

            self.coordinator._progress("stopping PS5LM")
            await self.hass.async_add_executor_job(client.stop_app)
            self.coordinator._progress(f"starting PS5LM with {option}")
            await self.hass.async_add_executor_job(client.start, None, client.ready_url, self.coordinator._progress)

            # PS5LM falls back to its own planner if it cannot read app-args.txt, so confirm what actually loaded.
            loaded = await self.hass.async_add_executor_job(client.loaded_model)
            if loaded and loaded != option:
                raise HomeAssistantError(f"PS5LM started with {loaded}, not {option}")

        try:
            await self.coordinator._operation("model switch", f"switching to {option}", switch,
                                              target_title=client.title_id, target_model=option)
        finally:
            self.coordinator.switching_to = None
