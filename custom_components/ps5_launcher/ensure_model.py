"""Workload-aware orchestration for a single console."""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .const import PS5SD_TITLE_ID
from .ps5client import ARGS_DIR, ARGS_NAME, PS5Error, PS5Interrupted


async def _executor(coordinator: Any, cancel: threading.Event, func: Any, *args: Any) -> Any:
    """Keep the operation lock until a blocking call actually finishes."""
    task = asyncio.ensure_future(coordinator.hass.async_add_executor_job(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel.set()
        # A caller can cancel repeatedly (for example during shutdown). Keep
        # ownership until the executor finishes, even after another cancel.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            try:
                task.result()
            except Exception:
                pass
        raise


async def _run_work(cancel: threading.Event, work: Callable[[threading.Event], Awaitable[Any]]) -> Any:
    """Keep ownership until the work coroutine has finished unwinding."""
    task = asyncio.ensure_future(work(cancel))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            try:
                task.result()
            except Exception:
                pass
        raise


def _launch_guard(coordinator: Any, source: str | None, target: str) -> bool:
    """Check the foreground and its workload immediately before a launch request."""
    foreground = coordinator.client.launch_foreground(source, target)
    if foreground == "empty":
        return True
    if foreground != "source":
        return False
    if source == PS5SD_TITLE_ID:
        library = coordinator.ps5sd.library()
        if not library or not library.authorized or library.switching:
            return False
        jobs = coordinator.ps5sd.job_counts()
        busy, _ = coordinator.ps5sd.activity()
        return (jobs == (0, 0) and busy is False
                and coordinator.client.launch_foreground(source, target) == "source")
    if source != coordinator.client.title_id or not coordinator.client.is_ready():
        return False
    if coordinator.client.fleet_worker(True) is not None:
        return False
    metrics = coordinator.client.fetch_metrics(True, True, False)
    idle = all(type(value := metrics.get(key)) in (int, float) and math.isfinite(value) and value == 0
               for key in ("requests_active", "requests_queued"))
    return idle and coordinator.client.launch_foreground(source, target) == "source"


async def ensure_model(coordinator: Any, app: str, model_id: str, policy: str, timeout: float,
                       epoch: int | None = None,
                       *, work: Callable[[threading.Event], Awaitable[Any]] | None = None) -> dict:
    """Ensure a model and optionally run work while retaining the console lock.

    Work must not return until the backend has definitively stopped using the
    model. The event requests cancellation; it does not cancel a backend job.
    """
    cancel = coordinator.cancel_ensure
    if epoch is None:
        epoch = getattr(coordinator, "ensure_epoch", 0)
    result = {"ready": False, "app": app, "model_id": model_id, "changed": False, "status": "failed"}
    prefix, separator, identifier = model_id.partition(":")
    if separator and prefix in ("ps5lm", "ps5sd"):
        if prefix != app.lower() or not identifier:
            result["error"] = "Model ID does not match the selected app"
            return result
        model_id = identifier

    async def execute(func: Any, *args: Any) -> Any:
        if cancel.is_set():
            raise PS5Interrupted("The ensure model operation was cancelled")
        value = await _executor(coordinator, cancel, func, *args)
        if cancel.is_set():
            raise PS5Interrupted("The ensure model operation was cancelled")
        return value

    async def snapshot() -> dict:
        return await coordinator._async_update_data()

    async def require_idle_target() -> None:
        """Recheck title and workload as close as possible to a model change."""
        while True:
            if cancel.is_set():
                raise PS5Interrupted("The ensure model operation was cancelled")
            current = await snapshot()
            active = current.get("active_app")
            if current.get("console") != "ready" or not active or active.name != app:
                raise HomeAssistantError("The active title changed before the model switch")
            if policy == "force" or current.get("busy") is False:
                return
            if policy == "reject":
                raise HomeAssistantError("Target workload is busy or unknown")
            await asyncio.sleep(2)

    async def transition() -> None:
        if policy == "reject" and coordinator.op_lock.locked():
            raise HomeAssistantError("Another PS5 operation is running")
        async with coordinator.op_lock:
            if getattr(coordinator, "unloading", False):
                raise HomeAssistantError("The PS5 integration is unloading")
            if getattr(coordinator, "ensure_epoch", 0) != epoch:
                raise HomeAssistantError("The queued ensure operation was cancelled by a stop or unload")
            cancel.clear()
            coordinator.pending, coordinator.step = "ensure_model", "Checking console"
            coordinator.async_update_listeners()
            try:
                async def prepare() -> None:
                    data = await snapshot()
                    title = PS5SD_TITLE_ID if app == "PS5SD" else coordinator.client.title_id
                    if data["console"] == "standby":
                        result["changed"] = True
                        await execute(coordinator.client.wake_and_wait, cancel)
                        data = await snapshot()
                        if data.get("console") == "ready" and data.get("app_identity") == "unknown":
                            # A suspended title may need Remote Play sign-in before
                            # its API answers. Resume only with title-specific mount
                            # evidence, and never launch a replacement in this step.
                            mounted = await execute(lambda: coordinator.client.app_process_alive(title, title_only=True))
                            if mounted is True:
                                ready_url = coordinator.ps5sd.ready_url if app == "PS5SD" else coordinator.client.ready_url
                                coordinator.launching_ps5sd = app == "PS5SD"
                                try:
                                    await execute(coordinator.client.start, title, ready_url, coordinator._progress,
                                                  cancel, None, True)
                                finally:
                                    coordinator.launching_ps5sd = False
                                data = await snapshot()
                    if data["console"] != "ready":
                        raise HomeAssistantError("Unable to verify that the console is awake")

                    initial_app = data.get("active_app")
                    initial_name = initial_app.name if initial_app else None
                    initial_known = data.get("app_identity") != "unknown"
                    while True:
                        if cancel.is_set():
                            raise PS5Interrupted("The ensure model operation was cancelled")
                        active = data.get("active_app")
                        image = data.get("ps5sd")
                        if not active and data.get("ps5lm_denial") and (app == "PS5LM" or policy != "force"):
                            raise HomeAssistantError(data["ps5lm_denial"])
                        if image is not None and not image.authorized and (app == "PS5SD" or policy != "force"):
                            raise HomeAssistantError(image.error or "PS5SD authentication failed")
                        if active and active.name == app:
                            if app == "PS5SD":
                                if image is None or not image.authorized:
                                    raise HomeAssistantError("PS5SD authentication or model information is unavailable")
                                if image.loaded == model_id and not image.switching and not image.standby and not image.error:
                                    result.update(ready=True, status="ready")
                                    return
                            else:
                                loaded = await execute(coordinator.client.loaded_model)
                                if coordinator.client.auth_denied:
                                    raise HomeAssistantError(coordinator.client.denied_reason or "PS5LM authentication failed")
                                if active.model_ready and loaded == model_id:
                                    result.update(ready=True, status="ready")
                                    return
                        if policy == "force" or (data.get("app_identity") != "unknown" and data.get("busy") is False):
                            break
                        if policy == "reject":
                            raise HomeAssistantError("Console workload or active title is busy or unknown")
                        await asyncio.sleep(2)
                        data = await snapshot()
                        if data["console"] != "ready":
                            raise HomeAssistantError("Console state changed while waiting")
                        observed = data.get("active_app")
                        observed_name = observed.name if observed else None
                        observed_known = data.get("app_identity") != "unknown"
                        if initial_known and observed_known and observed_name != initial_name:
                            raise HomeAssistantError("The active title changed while waiting")
                        if not initial_known and observed_known:
                            initial_known, initial_name = True, observed_name

                    active = data.get("active_app")
                    if not active or active.name != app:
                        # The PS5LM library is available through websrv even when
                        # another title is active. Reject a bad ID before switching.
                        if app == "PS5LM":
                            models = await execute(coordinator.client.list_models)
                            if model_id not in models:
                                raise HomeAssistantError("Requested PS5LM model is not loadable or the library is unavailable")
                        coordinator.step = f"Starting {app}"
                        ready_url = coordinator.ps5sd.ready_url if app == "PS5SD" else coordinator.client.ready_url
                        source = active.title_id if active else None
                        guard = None if policy == "force" else lambda: _launch_guard(coordinator, source, title)
                        result["changed"] = True
                        coordinator.launching_ps5sd = app == "PS5SD"
                        try:
                            await execute(coordinator.client.start, title, ready_url, coordinator._progress, cancel, guard)
                        finally:
                            coordinator.launching_ps5sd = False
                        data = await snapshot()
                        active = data.get("active_app")
                        if not active or active.name != app:
                            raise HomeAssistantError(f"Could not confirm {app} is the active title")

                    # The target can have resumed with work of its own. Never switch its
                    # model until a fresh observation confirms idle (unless forced).
                    while policy != "force" and data.get("busy") is not False:
                        if policy == "reject":
                            raise HomeAssistantError("Target workload is busy or unknown")
                        if cancel.is_set():
                            raise PS5Interrupted("The ensure model operation was cancelled")
                        await asyncio.sleep(2)
                        data = await snapshot()
                        active = data.get("active_app")
                        if data.get("console") != "ready" or not active or active.name != app:
                            raise HomeAssistantError("The active title changed while waiting")

                    if app == "PS5SD":
                        coordinator.step = "Checking PS5SD model"
                        coordinator.async_update_listeners()
                        library = await execute(coordinator.ps5sd.library)
                        if not library or not library.authorized:
                            raise HomeAssistantError("PS5SD authentication or model information is unavailable")
                        if model_id not in library.models.values():
                            raise HomeAssistantError("Requested PS5SD model is not loadable")
                        if library.loaded != model_id or library.switching or library.standby:
                            await require_idle_target()
                            result["changed"] = True
                            await execute(coordinator.ps5sd.switch_model, model_id, cancel)
                        library = await execute(coordinator.ps5sd.library)
                        if not library or not library.authorized or library.loaded != model_id or library.switching or library.standby or library.error:
                            raise HomeAssistantError("PS5SD did not confirm the requested model")
                    else:
                        coordinator.step = "Checking PS5LM model"
                        coordinator.async_update_listeners()
                        if await execute(coordinator.client.fleet_worker, True) is not None:
                            raise HomeAssistantError("PS5LM fleet workers have no local model")
                        models = await execute(coordinator.client.list_models)
                        if model_id not in models:
                            raise HomeAssistantError("Requested PS5LM model is not loadable")
                        loaded = await execute(coordinator.client.loaded_model)
                        if coordinator.client.auth_denied:
                            raise HomeAssistantError(coordinator.client.denied_reason or "PS5LM authentication failed")
                        if loaded != model_id:
                            args = await execute(coordinator.client.build_app_args_for_model, f"{model_id}.gguf", None)
                            if not args:
                                raise HomeAssistantError("Could not build model arguments")
                            await require_idle_target()
                            result["changed"] = True
                            await execute(coordinator.client.upload_file, ARGS_DIR, ARGS_NAME, args)
                            await require_idle_target()
                            await execute(coordinator.client.stop_app)
                            guard = None if policy == "force" else lambda: _launch_guard(coordinator, None, title)
                            await execute(coordinator.client.start, title, coordinator.client.ready_url, coordinator._progress, cancel, guard)
                        loaded = await execute(coordinator.client.loaded_model)
                        if coordinator.client.auth_denied or loaded != model_id:
                            raise HomeAssistantError(coordinator.client.denied_reason or "PS5LM did not confirm the requested model")
                    data = await snapshot()
                    observed = data.get("active_app")
                    if data.get("console") != "ready" or not observed or observed.name != app:
                        raise HomeAssistantError("The active title changed during the operation")
                    if app == "PS5SD":
                        image = data.get("ps5sd")
                        if not image or not image.authorized or image.loaded != model_id or image.switching or image.standby or image.error:
                            raise HomeAssistantError("PS5SD no longer reports the requested model as ready")
                    elif not observed.model_ready or observed.model != model_id:
                        raise HomeAssistantError("PS5LM no longer reports the requested model as ready")
                    result.update(ready=True, status="ready")
                await prepare()
                if result["ready"] and work is not None:
                    if cancel.is_set():
                        raise PS5Interrupted("The operation was cancelled before work began")
                    coordinator.step = "Running workload"
                    coordinator.async_update_listeners()
                    try:
                        value = await _run_work(cancel, work)
                    except Exception as err:
                        raise HomeAssistantError("Workload failed; backend state may be unknown") from err
                    if cancel.is_set():
                        raise PS5Interrupted("The workload wait was cancelled")
                    result["value"] = value
            finally:
                coordinator.pending, coordinator.step = None, ""
                coordinator.async_update_listeners()
                await coordinator.async_request_refresh()

    try:
        async with asyncio.timeout(timeout):
            await transition()
    except TimeoutError:
        result.update(ready=False, status="timeout", error="Timed out waiting for the console or model")
    except (HomeAssistantError, PS5Error) as err:
        result.update(ready=False, status="failed", error=str(err))
    except Exception:
        # Do not expose arbitrary exception text, which may contain endpoint
        # credentials or other data from a third-party client.
        result.update(ready=False, status="failed", error="Unexpected error while preparing the model or running work")
    return result
