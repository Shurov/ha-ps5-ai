"""The two AI backends behind the shared console lifecycle.

These adapters do not launch or stop titles on their own initiative.  In
particular, a failed probe is not evidence that a different title is running.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any, Protocol

from homeassistant.exceptions import HomeAssistantError

from .const import PS5SD_TITLE_ID
from .ps5client import ARGS_DIR, ARGS_NAME, PS5Error
from .ps5sd import PS5SDLibrary


@dataclass(frozen=True)
class ActiveApp:
    """The confirmed app and model state shared by the controls and sensors."""

    name: str
    title_id: str
    model: str | None = None
    model_ready: bool = False
    loading_model: str | None = None
    queue_count: int | None = None
    model_family: str | None = None
    standby: bool = False
    switching: bool = False
    error: str | None = None


@dataclass(frozen=True)
class Workload:
    """Unknown activity is represented by None, never by idle."""

    busy: bool | None = None
    active_count: int | None = None
    console_metrics: dict[str, Any] | None = None


@dataclass(frozen=True)
class BackendProbe:
    """Evidence from one backend; None means the probe could not confirm it."""

    running: bool | None = None
    ready: bool | None = None
    library: PS5SDLibrary | None = None


@dataclass(frozen=True)
class BackendCapabilities:
    """Counts distinguish a supported zero from unsupported telemetry."""

    active_count: bool
    queued_count: bool
    in_place_switch: bool


class Backend(Protocol):
    """Small contract for the two built-in, non-extensible backends."""

    capabilities: BackendCapabilities

    async def probe(self) -> BackendProbe: ...
    async def model_library(self) -> dict[str, str] | None: ...
    async def workload(self, metrics: dict, *, ready: bool | None = None, worker: bool = False,
                       library: PS5SDLibrary | None = None, jobs: tuple[int, int] | None = None) -> Workload: ...
    async def switch_model(self, label: str, models: dict[str, str]) -> None: ...


class PS5LMBackend:
    """PS5LM uses websrv model files and a title restart for switching."""

    capabilities = BackendCapabilities(active_count=True, queued_count=True, in_place_switch=False)

    def __init__(self, coordinator: Any, hass: Any | None = None) -> None:
        self.coordinator = coordinator
        self.hass = hass or coordinator.hass

    async def probe(self) -> BackendProbe:
        running, ready = await self.coordinator._app_state()
        return BackendProbe(running=running, ready=ready)

    async def model_library(self) -> dict[str, str] | None:
        models = await self.hass.async_add_executor_job(self.coordinator.client.list_models)
        return {name: name for name in models} if models else None

    async def workload(self, metrics: dict, *, ready: bool | None = None, worker: bool = False,
                       library: PS5SDLibrary | None = None, jobs: tuple[int, int] | None = None) -> Workload:
        if not ready or worker:
            return Workload()
        def count(key: str) -> int | None:
            value = metrics.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0 and value == int(value):
                return int(value)
            return None

        active, queued = count("requests_active"), count("requests_queued")
        if (active is not None and active > 0) or (queued is not None and queued > 0):
            return Workload(busy=True, active_count=active)
        if active is not None and queued is not None:
            return Workload(busy=False, active_count=active)
        return Workload(active_count=active)

    def observed_app(self, ready: bool | None, worker: bool, metrics: dict, loading: str | None) -> ActiveApp:
        model_ready = bool(ready and not worker)
        queued = metrics.get("requests_queued")
        return ActiveApp(
            "PS5LM", self.coordinator.client.title_id, metrics.get("model") if model_ready else None, model_ready,
            loading_model=loading if not model_ready else None,
            queue_count=int(queued) if model_ready and isinstance(queued, (int, float)) and math.isfinite(queued) and queued >= 0 else None,
        )

    async def switch_model(self, label: str, models: dict[str, str]) -> None:
        if label not in models:
            raise HomeAssistantError(f"{label} is not one of the models on the console")
        coordinator, client = self.coordinator, self.coordinator.client
        if not coordinator.console_is_on():
            raise HomeAssistantError("The console is off or unreachable")
        if await self.hass.async_add_executor_job(client.fleet_worker, True) is not None:
            raise HomeAssistantError(
                "PS5LM is set up as a fleet worker (fleet-worker.txt on the console), so it serves no model of its own. "
                "Delete that file and restart PS5LM to choose a model here."
            )

        async def switch() -> None:
            coordinator.switching_to = label
            text = await self.hass.async_add_executor_job(client.build_app_args_for_model, f"{label}.gguf", None)
            if not text:
                raise HomeAssistantError(f"Could not build the arguments for {label}")
            try:
                await self.hass.async_add_executor_job(client.upload_file, ARGS_DIR, ARGS_NAME, text)
            except PS5Error as err:
                raise HomeAssistantError(f"Could not write {ARGS_NAME} on the console: {err}") from err
            coordinator._progress("stopping PS5LM")
            await self.hass.async_add_executor_job(client.stop_app)
            coordinator._progress(f"starting PS5LM with {label}")
            await self.hass.async_add_executor_job(client.start, None, client.ready_url, coordinator._progress)
            loaded = await self.hass.async_add_executor_job(client.loaded_model)
            if loaded and loaded != label:
                raise HomeAssistantError(f"PS5LM started with {loaded}, not {label}")

        try:
            await coordinator._operation("model switch", f"switching to {label}", switch,
                                         target_title=client.title_id, target_model=label)
        finally:
            coordinator.switching_to = None


class PS5SDBackend:
    """PS5SD switches models in place and has separate workload telemetry."""

    capabilities = BackendCapabilities(active_count=False, queued_count=True, in_place_switch=True)

    def __init__(self, coordinator: Any, hass: Any | None = None) -> None:
        self.coordinator = coordinator
        self.hass = hass or coordinator.hass

    async def probe(self) -> BackendProbe:
        library = await self.hass.async_add_executor_job(self.coordinator.ps5sd.library)
        return BackendProbe(running=True if library is not None else None, library=library)

    async def model_library(self) -> dict[str, str] | None:
        library = (self.coordinator.data or {}).get("ps5sd")
        return library.models if library is not None and library.authorized else None

    async def workload(self, metrics: dict, *, ready: bool | None = None, worker: bool = False,
                       library: PS5SDLibrary | None = None, jobs: tuple[int, int] | None = None) -> Workload:
        if library is None or not library.authorized:
            return Workload()
        busy, console = await self.hass.async_add_executor_job(self.coordinator.ps5sd.activity)
        if (jobs is not None and (jobs[0] > 0 or jobs[1] > 0)) or busy is True:
            return Workload(busy=True, console_metrics=console)
        if jobs is not None and busy is False and not library.switching:
            return Workload(busy=False, console_metrics=console)
        return Workload(console_metrics=console)

    def observed_app(self, library: PS5SDLibrary, jobs: tuple[int, int] | None) -> ActiveApp:
        loaded = None if library.switching or library.standby else library.loaded_label
        return ActiveApp(
            "PS5SD", PS5SD_TITLE_ID, loaded, bool(loaded and library.authorized),
            loading_model=library.label_for(library.active) if library.switching else None,
            queue_count=jobs[0] if jobs is not None else None,
            model_family=library.family if loaded else None,
            standby=library.standby, switching=library.switching, error=library.error,
        )

    async def switch_model(self, label: str, models: dict[str, str]) -> None:
        library = (self.coordinator.data or {}).get("ps5sd")
        if library is None or not library.authorized:
            raise HomeAssistantError("PS5SD model information is unavailable or unauthorized")
        if library.switching:
            raise HomeAssistantError("PS5SD is already loading a model")
        if label not in models:
            raise HomeAssistantError(f"{label} is not a loadable PS5SD model")

        async def switch() -> None:
            cancel = self.coordinator.cancel_model_switch
            cancel.clear()
            task = asyncio.ensure_future(self.hass.async_add_executor_job(
                self.coordinator.ps5sd.switch_model, models[label], cancel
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

        await self.coordinator._operation("ps5sd model switch", f"Switching PS5SD to {label}", switch,
                                          target_title=PS5SD_TITLE_ID, target_model=label)

