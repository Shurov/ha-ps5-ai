"""PS5LM: run PS5LM (llama.cpp) on a jailbroken PS5 on demand from Home Assistant: wake, start, stop, rest mode."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, TypedDict

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import intent
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_API_URL,
    CONF_CONSOLE_INTERVAL,
    CONF_CONSOLE_METRICS,
    CONF_EXPORTER_PORT,
    CONF_LLM_METRICS,
    CONF_MORNING,
    CONF_PS5LM_API_KEY,
    CONF_PS5SD_API_KEY,
    CONF_PS5SD_API_URL,
    CONF_READY_URL,
    CONF_REGIST_KEY,
    CONF_SCAN_INTERVAL,
    CONF_TITLE_ID,
    CONF_WEB_PORT,
    DEFAULT_API_PORT,
    DEFAULT_CONSOLE_INTERVAL,
    DEFAULT_CONSOLE_METRICS,
    DEFAULT_EXPORTER_PORT,
    DEFAULT_LLM_METRICS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TITLE_ID,
    DEFAULT_WEB_PORT,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    PS5SD_TITLE_ID,
    SERVICE_STANDBY,
    SERVICE_START_APP,
    SERVICE_STOP_APP,
    SERVICE_ENSURE_MODEL,
    SERVICE_WAKE,
)
from .backends import ActiveApp, PS5LMBackend, PS5SDBackend
from .metrics import model_metrics_to_show
from .ps5client import PS5Client, PS5Error, PS5Interrupted, should_scrape_console
from .ps5sd import PS5SDClient, PS5SDLibrary
from .ps5sd_events import PS5SDEvents

CONSOLE_KEYS = (
    "cpu_temp", "soc_temp_max", "fan_pct", "uptime_s", "app_memory",
    "internal_free", "usb_free", "soc_power_w", "fan_mode",
)


class ObservedSnapshot(TypedDict):
    """One poll's observations, distinct from requested operations.

    A missing or unreachable title is unknown, not necessarily stopped. Cached
    console exporter scrape attempts retain their own monotonic timestamp,
    separate from this poll; a scrape can still fail or return no metrics.
    """

    console: str
    console_reachable: bool | None
    app_running: bool | None
    app_ready: bool | None
    worker: bool
    metrics: dict[str, Any]
    ps5sd: PS5SDLibrary | None
    active_app: ActiveApp | None
    app_identity: Literal["running", "absent", "unknown"]
    last_confirmed_app: str | None
    busy: bool | None
    ps5lm_denial: str | None
    observed_at: datetime
    console_scrape_attempted_at: float | None


class OperationOutcome(TypedDict):
    """The result of a request; it is not evidence of observed state."""

    name: str
    outcome: str
    target_title: str | None
    target_model: str | None
    error: str | None
    completed_at: str

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SWITCH, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("title_id"): cv.string,
        vol.Optional("ready_url"): cv.string,
        vol.Optional("wait", default=False): cv.boolean,
        vol.Optional("wait_for", default="app"): vol.In(("app", "model")),
    }
)

ENSURE_MODEL_SCHEMA = vol.Schema({
    vol.Optional("config_entry_id"): cv.string,
    vol.Required("app"): vol.In(("PS5LM", "PS5SD")),
    vol.Required("model_id"): vol.All(cv.string, vol.Length(min=1)),
    vol.Optional("busy_policy", default="reject"): vol.In(("wait", "reject", "force")),
    vol.Optional("timeout", default=900): vol.All(vol.Coerce(int), vol.Range(min=1, max=3600)),
    vol.Optional("wait", default=True): cv.boolean,
})

# plain-language labels for what the start sequence reports
STEP_LABELS = {
    "waking the console": "Waking the console",
    "console awake": "Console awake",
    "waiting for websrv": "Waiting for the console to finish booting",
    "launching the app": "Starting PS5LM",
    "resuming the app": "Resuming PS5LM",
    "app launched": "PS5LM started",
    "waiting for the ready URL": "Loading the model",
    "waiting for the fleet worker": "Starting the fleet worker",
    "app already running": "PS5LM already running",
}
FAILURE_SHOWN_FOR = 300  # seconds a failed start or stop stays in the Status sensor
CANCEL_WAIT = 20  # seconds a stop request waits for a start it cancelled to wind down
REFRESH_ON = {"console awake", "app launched", "signed in via Remote Play", "done"}


class PS5Coordinator(DataUpdateCoordinator[ObservedSnapshot]):
    """Polls the console, and runs one operation at a time (wake, rest mode, start app, stop app)."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: PS5Client, scan_interval: int = DEFAULT_SCAN_INTERVAL,
                 console_interval: int = DEFAULT_CONSOLE_INTERVAL, ps5sd_key: str = "", ps5sd_url: str = "") -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"PS5 {entry.data[CONF_HOST]}",
                         update_interval=timedelta(seconds=max(MIN_SCAN_INTERVAL, scan_interval)))
        self.client = client
        self.ps5sd = PS5SDClient(client.host, ps5sd_key, ps5sd_url)
        self.ps5sd_events = PS5SDEvents(
            async_get_clientsession(hass), self.ps5sd.base_url, self.ps5sd.api_key,
            self._stream_changed, self._stream_completed,
        )
        self._events_enabled = bool({**entry.data, **entry.options}.get("ps5sd_events", False))
        self.launching_ps5sd = False
        self.console_interval = console_interval
        self._console_at: float | None = None
        self._console_last: dict[str, float] = {}
        self._model_last: dict[str, float | str] = {}
        self.switching_to: str | None = None  # the model a running switch is loading, so the sensors can name it
        self.op_lock = asyncio.Lock()
        self.cancel_start = threading.Event()  # set by a stop or rest-mode request to end a start that is still waiting
        self.cancel_model_switch = threading.Event()
        self.cancel_ensure = threading.Event()
        self.ensure_epoch = 0
        self.unloading = False
        self.pending: str | None = None  # console_on, console_off, app_on, app_off while an operation runs
        self.step: str = ""
        self.last_result: str | None = None
        self.last_operation: OperationOutcome | None = None
        self.failure: tuple[str, float] | None = None  # (reason, when) of the last failed operation, shown in Status for a while
        self._failure_operation: str | None = None

    def _stream_changed(self) -> None:
        """Publish stream observations through the coordinator's existing snapshot."""
        if not self.data:
            return
        data = dict(self.data)
        metrics = dict(data.get("metrics") or {})
        progress = self.ps5sd_events.fresh_progress()
        if progress is None:
            metrics.pop("ps5sd_phase_progress", None)
        else:
            metrics["ps5sd_phase_progress"] = round(100 * progress["step"] / progress["steps"], 1)
            # A progress event is positive workload evidence, even for synchronous jobs.
            data["busy"] = True
        if self.ps5sd_events.jobs and any(self.ps5sd_events.jobs):
            data["busy"] = True
        data["metrics"] = metrics
        # Do not reset the coordinator's polling timer: it reconciles missed events.
        self.data = data
        self.async_update_listeners()

    def _stream_completed(self, event: dict) -> None:
        self.hass.bus.async_fire(f"{DOMAIN}_ps5sd_job", {
            "config_entry_id": self.config_entry.entry_id, **event,
        })

    async def _app_state(self) -> tuple[bool | None, bool | None]:
        """Probe the sandbox and readiness without exporter reads during polling."""
        running = await self.hass.async_add_executor_job(self.client.app_running)
        if running and self.client.ready_url:
            return running, await self.hass.async_add_executor_job(self.client.is_ready)
        return running, None

    async def _async_update_data(self) -> ObservedSnapshot:
        text_backend = PS5LMBackend(self)
        image_backend = PS5SDBackend(self)
        state = await self.hass.async_add_executor_job(self.client.state)
        running = ready = None
        worker = False
        ps5sd = None
        previous = self.data or {}
        image_jobs = None
        identity: Literal["running", "absent", "unknown"] = "unknown"
        ps5lm_denial = None
        if state == "ready":
            # Prefer the last confirmed title before probing the other. In particular this avoids sending
            # PS5LM probes and extra exporter reads during steady-state image generation.
            image_first = previous.get("ps5sd") is not None
            if image_first:
                ps5sd = (await image_backend.probe()).library
            if ps5sd is None:
                probe = await text_backend.probe()
                running, ready = probe.running, probe.ready
                reason = getattr(self.client, "denied_reason", None)
                if running and not ready and isinstance(reason, str):
                    ps5lm_denial = reason
                if not ready and not image_first:
                    ps5sd = (await image_backend.probe()).library
            if ps5sd is not None:
                running, ready = False, None
                identity = "running"
                if ps5sd.authorized:
                    image_jobs = await self.hass.async_add_executor_job(self.ps5sd.job_counts)
            elif ready:
                identity = "running"
            else:
                # A sandbox can outlive its title, and the workload may be active.
                # Do not read the exporter to decide whether that title is still mounted.
                running, ready = None, None
            if identity == "running" and running:
                worker = await self.hass.async_add_executor_job(self.client.fleet_worker) is not None
        elif state == "standby":
            identity = "absent"

        # Read current model telemetry before deciding whether the exporter is safe.
        fresh = await self.hass.async_add_executor_job(
            self.client.fetch_metrics, state == "ready", bool(running), False,
        )
        busy = None
        active_count = None
        image_console = {}
        if ps5sd is not None and ps5sd.authorized:
            workload = await image_backend.workload(fresh, library=ps5sd, jobs=image_jobs)
            busy, image_console = workload.busy, workload.console_metrics or {}
        elif ps5sd is None and identity == "running" and running and ready and not worker:
            workload = await text_backend.workload(fresh, ready=ready, worker=worker)
            busy, active_count = workload.busy, workload.active_count
        elif identity == "absent" and state == "ready":
            busy = False
        stream = getattr(self, "ps5sd_events", None)
        if (ps5sd is not None and ps5sd.authorized and stream is not None
                and (stream.fresh_progress() is not None or (stream.jobs and any(stream.jobs)))):
            busy = True
        scrape = (state == "ready" and self.client.console_metrics and busy is False
                  and should_scrape_console(time.monotonic(), self._console_at, self.console_interval, False))
        if state != "ready" or not self.client.console_metrics:
            self._console_last, self._console_at = {}, None
        else:
            if scrape:
                console = await self.hass.async_add_executor_job(self.client.fetch_metrics, True, False, True)
                self._console_at = time.monotonic()
                self._console_last = {key: console[key] for key in CONSOLE_KEYS if key in console}
            if ps5sd is not None and ps5sd.authorized:
                self._console_last.update(image_console)
        if not running:
            self._console_last.pop("app_memory", None)
        if ps5sd is None or not ps5sd.authorized:
            self._console_last.pop("fan_mode", None)

        # The prior text performance readings can bridge a deliberate PS5LM restart only.
        # Model identity and the generic queue always come from the current backend.
        text_metrics = {key: value for key, value in fresh.items() if key not in CONSOLE_KEYS and key != "model"}
        restarting_text = state == "ready" and ps5sd is None and (
            self.switching_to is not None or (self.pending == "app_on" and not self.launching_ps5sd)
        )
        if ps5sd is not None or state != "ready" or identity == "unknown":
            self._model_last = {}
            shown = {}
        else:
            shown, self._model_last = model_metrics_to_show(text_metrics, self._model_last, restarting_text)
        metrics = {**self._console_last, **shown}
        if active_count is not None:
            metrics["active_job_count"] = active_count

        active = None
        if ps5sd is not None:
            active = image_backend.observed_app(ps5sd, image_jobs)
        elif identity == "running" and running:
            active = text_backend.observed_app(ready, worker, fresh, self.switching_to)
        elif identity == "running":
            active = ActiveApp("PS5SD", PS5SD_TITLE_ID)
        if active is not None:
            if active.model is not None:
                metrics["model"] = active.model
            if active.queue_count is not None:
                metrics["job_queue_count"] = active.queue_count
        last_confirmed = active.name if active else previous.get("last_confirmed_app")
        if identity == "absent":
            last_confirmed = None
        stream_active = (getattr(self, "_events_enabled", False) and not self.unloading and not self.pending
                         and state == "ready" and ps5sd is not None and ps5sd.authorized)
        if stream_active:
            self.ps5sd_events.start()
            progress = self.ps5sd_events.fresh_progress()
            if progress is not None:
                metrics["ps5sd_phase_progress"] = round(100 * progress["step"] / progress["steps"], 1)
                busy = True
            if self.ps5sd_events.jobs and any(self.ps5sd_events.jobs):
                busy = True
        elif stream is not None and (stream.task is not None or stream.unsupported):
            await stream.stop()
        return {"console": state or "off", "console_reachable": True if state in ("ready", "standby") else None,
                "app_running": running, "app_ready": ready, "worker": worker,
                "metrics": metrics, "ps5sd": ps5sd, "active_app": active, "app_identity": identity,
                "last_confirmed_app": last_confirmed, "busy": busy, "ps5lm_denial": ps5lm_denial,
                "observed_at": datetime.now(timezone.utc), "console_scrape_attempted_at": self._console_at}

    # -- what the entities show -------------------------------------------------------------------------------------
    @property
    def status(self) -> str:
        if self.pending:
            return self.step or "Working"
        data = self.data or {}
        active: ActiveApp | None = data.get("active_app")
        operation = getattr(self, "last_operation", None) or {}
        target_reached = (active is not None and active.model_ready
                          and operation.get("target_title") == active.title_id
                          and (operation.get("target_model") is None or operation["target_model"] == active.model)
                          and operation.get("name") in ("app_on", "model switch", "ps5sd model switch"))
        if self.failure and not target_reached and time.monotonic() - self.failure[1] < FAILURE_SHOWN_FOR:
            return f"Failed: {self.failure[0]}"[:255]
        console = data.get("console")
        if console == "standby":
            return "Rest mode"
        if console != "ready":
            return "Off or unreachable"
        if data.get("app_identity") == "unknown":
            return data.get("ps5lm_denial") or "Active app unknown"
        if active is not None and active.name == "PS5SD":
            if active.error:
                return f"PS5SD: {active.error}"[:255]
            if active.switching:
                target = active.loading_model or "the model"
                return f"PS5SD loading {target}"[:255]
            if active.standby:
                return "PS5SD in standby"
            return "PS5SD model ready" if active.model_ready else "PS5SD running"
        if data.get("app_running"):
            if data.get("worker"):
                return "Fleet worker ready" if data.get("app_ready") else "Starting the fleet worker"
            if reason := getattr(self.client, "denied_reason", None):
                return reason
            if self.client.ready_url:
                return "Model ready" if data.get("app_ready") else "Loading the model"
            return "PS5LM running"
        return "Console on, PS5LM off"

    # The switches show only the real state; the Status sensor shows what is in progress.
    def console_is_on(self) -> bool:
        return bool(self.data and self.data["console"] == "ready")

    def app_is_on(self) -> bool:
        return bool(self.data and self.data["console"] == "ready" and self.data["app_running"])

    def _set_step(self, message: str) -> None:
        # the sign-in runs next to the launch; once the app is up, its late messages would step the status backwards
        if self.step in ("PS5LM started", "PS5SD started", "Loading the model", "Waiting for PS5SD") and (
            message.startswith(("signed in", "signing in", "Remote Play sign-in", "sign-in"))
        ):
            return
        label = STEP_LABELS.get(message)
        if label and self.launching_ps5sd:
            label = label.replace("PS5LM", "PS5SD")
            if message == "waiting for the ready URL":
                label = "Waiting for PS5SD"
        self.step = label or (
            "Signing in" if message.startswith("signing in via") else
            "Signing in (retrying)" if message.startswith("Remote Play sign-in failed") else
            "Signed in" if message.startswith("signed in") else
            message[:1].upper() + message[1:]
        )
        self.async_update_listeners()
        if message in REFRESH_ON:
            self.hass.async_create_task(self.async_request_refresh())

    def _progress(self, message: str) -> None:
        _LOGGER.info("%s: %s", self.client.host, message)
        self.hass.loop.call_soon_threadsafe(self._set_step, message)

    # -- operations -------------------------------------------------------------------------------------------------
    async def _operation(self, name: str, first_step: str, work: Callable[[], Awaitable[Any]],
                         *, target_title: str | None = None, target_model: str | None = None) -> Any:
        if self.op_lock.locked():
            raise HomeAssistantError("another PS5 operation is still running")
        async with self.op_lock:
            started = time.monotonic()
            self.failure = None
            self._failure_operation = None
            self.pending, self.step = name, first_step
            if name in ("app_on", "app_off", "console_off") and getattr(self, "ps5sd_events", None):
                await self.ps5sd_events.stop()
            self.async_update_listeners()
            outcome, error = "success", None
            try:
                result = await work()
            except PS5Interrupted as err:
                # Not a failure to show: the console did something else meanwhile, and Status should say what it does now.
                _LOGGER.info("%s: %s stopped: %s", self.client.host, name, err)
                outcome, error = "cancelled", str(err)
                self.last_result = f"stopped: {err}"
            except asyncio.CancelledError:
                outcome, error = "cancelled", "Operation cancelled"
                self.last_result = "stopped: Operation cancelled"
                raise
            except Exception as err:
                outcome, error = "failed", str(err)
                self.last_result = f"failed: {err}"
                self.failure = (str(err), time.monotonic())
                self._failure_operation = name
                if isinstance(err, PS5Error):
                    raise HomeAssistantError(str(err)) from err
                raise
            else:
                self.last_result = (f"{result} in {time.monotonic() - started:.0f} s"
                                    if name == "app_off" and isinstance(result, str)
                                    else f"ok in {time.monotonic() - started:.0f} s")
                return result
            finally:
                self.last_operation = {"name": name, "outcome": outcome, "target_title": target_title,
                                       "target_model": target_model, "error": error,
                                       "completed_at": datetime.now(timezone.utc).isoformat()}
                self.pending, self.step = None, ""
                await self.async_request_refresh()

    async def async_console_on(self) -> None:
        """Wake the console from rest mode and wait until it is awake. Does not start any app."""
        await self._operation("console_on", "Waking the console", lambda: self.hass.async_add_executor_job(self.client.wake_and_wait))

    async def _cancel_pending_start(self) -> None:
        """Cancel an in-progress start, model switch or ensure before stop, rest or unload."""
        # A stop or unload also invalidates ensure requests already queued
        # behind the operation being cancelled.
        self.ensure_epoch = getattr(self, "ensure_epoch", 0) + 1
        if self.pending not in ("app_on", "ps5sd model switch", "ensure_model"):
            return
        if self.pending == "app_on":
            self.cancel_start.set()
        elif self.pending == "ps5sd model switch":
            self.cancel_model_switch.set()
        else:
            self.cancel_ensure.set()
        try:
            async with asyncio.timeout(CANCEL_WAIT):
                async with self.op_lock:  # the start releases it once its wait has ended
                    pass
        except TimeoutError as err:
            raise HomeAssistantError("the operation did not stop in time; try again in a moment") from err

    async def async_console_off(self) -> None:
        """Put the console in rest mode (this also ends the running app)."""
        await self._cancel_pending_start()
        await self._operation("console_off", "Sending the console to rest mode", lambda: self.hass.async_add_executor_job(self.client.standby))

    async def async_app_on(self, title_id: str | None = None, ready_url: str | None = None, wait_for: str = "app") -> None:
        """Wake the console if needed, sign in, start PS5LM and wait for the model if a health URL is set."""
        if title_id == PS5SD_TITLE_ID and ready_url is None:
            ready_url = self.ps5sd.ready_url
        if not self.op_lock.locked():
            self.cancel_start.clear()

        async def launch() -> None:
            self.launching_ps5sd = title_id == PS5SD_TITLE_ID
            try:
                await self.hass.async_add_executor_job(
                    self.client.start, title_id, ready_url, self._progress, self.cancel_start
                )
                if wait_for == "model":
                    if title_id == PS5SD_TITLE_ID:
                        await self.hass.async_add_executor_job(self.ps5sd.wait_for_model, self.cancel_start)
                    elif await self.hass.async_add_executor_job(self.client.fleet_worker) is not None:
                        raise PS5Error("fleet workers have no local model to wait for")
                    else:
                        if ready_url is not None and ready_url != self.client.ready_url:
                            await self.hass.async_add_executor_job(
                                self.client._wait_until_ready, self.client.ready_url, title_id or self.client.title_id, self.cancel_start
                            )
                        model = await self.hass.async_add_executor_job(self.client.loaded_model)
                        if self.client.auth_denied:
                            raise PS5Error(self.client.denied_reason or "PS5LM authentication failed")
                        if not model:
                            raise PS5Error("PS5LM did not provide authenticated model information")
            finally:
                self.launching_ps5sd = False

        await self._operation("app_on", "Starting", launch, target_title=title_id or self.client.title_id)

    async def async_stop_active_app(self) -> None:
        """Close the active AI title, preserving the console's power state."""
        await self._cancel_pending_start()
        await self._operation(
            "app_off", "Stopping the AI app",
            lambda: self.hass.async_add_executor_job(self.client.stop_active_app, self.ps5sd.ready_url),
        )

    async def async_app_off(self) -> None:
        """Close the running app. The console stays on."""
        await self._cancel_pending_start()
        await self._operation("app_off", "Stopping PS5LM", lambda: self.hass.async_add_executor_job(self.client.stop_app))


@dataclass
class PS5Data:
    coordinator: PS5Coordinator


type PS5ConfigEntry = ConfigEntry[PS5Data]


SPEECH = {
    "el": {
        "none": "Δεν έχει ρυθμιστεί PS5.",
        "already": "Το τοπικό μοντέλο τρέχει ήδη.",
        "starting": "Εντάξει, ξεκινάω το τοπικό μοντέλο. Θα είναι έτοιμο σε περίπου δύο λεπτά.",
        "stopping": "Εντάξει, το PS5 πάει για ύπνο.",
        "busy": "Το PS5 είναι απασχολημένο, δοκίμασε ξανά σε λίγο.",
        "asleep": "Το PS5 κοιμάται ήδη.",
    },
    "en": {
        "none": "No PS5 is configured.",
        "already": "The local model is already running.",
        "starting": "OK, starting the local model. It will be ready in about two minutes.",
        "stopping": "OK, sending the PS5 to sleep.",
        "busy": "The PS5 is busy, try again in a moment.",
        "asleep": "The PS5 is already asleep.",
    },
}


class PS5Intent(intent.IntentHandler):
    """Voice commands for Assist: start the local model (PS5Start) or send the PS5 to sleep (PS5Stop)."""

    def __init__(self, intent_type: str) -> None:
        self.intent_type = intent_type

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        hass = intent_obj.hass
        speech = SPEECH["el" if (intent_obj.language or "").startswith("el") else "en"]
        response = intent_obj.create_response()
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
        if not entries:
            response.async_set_speech(speech["none"])
            return response
        coordinator: PS5Coordinator = entries[0].runtime_data.coordinator
        if coordinator.op_lock.locked() and (self.intent_type == "PS5Start" or coordinator.pending not in ("app_on", "ps5sd model switch")):
            response.async_set_speech(speech["busy"])
        elif self.intent_type == "PS5Start":
            if coordinator.app_is_on():
                response.async_set_speech(speech["already"])
            else:
                hass.async_create_background_task(_log_failure(coordinator.async_app_on()), f"{DOMAIN}_voice_start")
                response.async_set_speech(speech["starting"])
        else:
            if not coordinator.console_is_on():
                response.async_set_speech(speech["asleep"])
            else:
                hass.async_create_background_task(_log_failure(coordinator.async_console_off()), f"{DOMAIN}_voice_stop")
                response.async_set_speech(speech["stopping"])
        return response


async def _log_failure(coro: Awaitable[None]) -> None:
    try:
        await coro
    except HomeAssistantError as err:
        _LOGGER.error("PS5LM operation failed: %s", err)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the services and the voice intents once for the domain."""
    intent.async_register(hass, PS5Intent("PS5Start"))
    intent.async_register(hass, PS5Intent("PS5Stop"))

    def coordinator_for(call: ServiceCall) -> PS5Coordinator:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
        wanted = call.data.get("config_entry_id")
        if wanted:
            entries = [e for e in entries if e.entry_id == wanted]
        if len(entries) != 1:
            raise ServiceValidationError("pass config_entry_id: there is not exactly one PS5 configured")
        return entries[0].runtime_data.coordinator

    async def in_background(coro: Awaitable[None]) -> None:
        try:
            await coro
        except HomeAssistantError as err:
            _LOGGER.error("PS5LM operation failed: %s", err)

    async def handle_wake(call: ServiceCall) -> None:
        coro = coordinator_for(call).async_console_on()
        if call.data["wait"]:
            await coro
        else:
            hass.async_create_background_task(in_background(coro), f"{DOMAIN}_wake")

    async def handle_standby(call: ServiceCall) -> None:
        await coordinator_for(call).async_console_off()

    async def handle_start_app(call: ServiceCall) -> None:
        coro = coordinator_for(call).async_app_on(call.data.get("title_id"), call.data.get("ready_url"), call.data.get("wait_for", "app"))
        if call.data["wait"]:
            await coro
        else:
            hass.async_create_background_task(in_background(coro), f"{DOMAIN}_start_app")

    async def handle_stop_app(call: ServiceCall) -> None:
        await coordinator_for(call).async_app_off()

    async def handle_ensure_model(call: ServiceCall) -> dict:
        from .ensure_model import ensure_model

        coordinator = coordinator_for(call)
        data = call.data
        coro = ensure_model(coordinator, data["app"], data["model_id"], data["busy_policy"], data["timeout"],
                            coordinator.ensure_epoch)
        if data["wait"]:
            return await coro

        async def run() -> None:
            result = await coro
            if not result["ready"]:
                _LOGGER.warning("PS5 ensure model failed: %s", result.get("error", result["status"]))

        hass.async_create_background_task(run(), f"{DOMAIN}_ensure_model")
        return {"ready": False, "app": data["app"], "model_id": data["model_id"], "changed": False, "status": "started"}

    hass.services.async_register(DOMAIN, SERVICE_WAKE, handle_wake, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_STANDBY, handle_standby, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_START_APP, handle_start_app, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_STOP_APP, handle_stop_app, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ENSURE_MODEL, handle_ensure_model,
                                 schema=ENSURE_MODEL_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    return True


def api_url_for(options: dict) -> str:
    """PS5LM's base URL: the configured one, else derived from an older health URL, else http://<host>:8081."""
    if url := (options.get(CONF_API_URL) or "").strip().rstrip("/"):
        return url
    if old := (options.get(CONF_READY_URL) or "").strip():
        return old.rsplit("/health", 1)[0].rstrip("/")
    return f"http://{options[CONF_HOST]}:{DEFAULT_API_PORT}"


async def async_setup_entry(hass: HomeAssistant, entry: PS5ConfigEntry) -> bool:
    # options win over the values from the first setup; the keys may live in either
    options = {**entry.data, **entry.options}
    client = PS5Client(
        host=entry.data[CONF_HOST],
        regist_key=options[CONF_REGIST_KEY],
        morning=options[CONF_MORNING],
        title_id=options.get(CONF_TITLE_ID, DEFAULT_TITLE_ID),
        web_port=int(options.get(CONF_WEB_PORT, DEFAULT_WEB_PORT)),
        ready_url=f"{api_url_for(options)}/health",
        exporter_port=int(options.get(CONF_EXPORTER_PORT, DEFAULT_EXPORTER_PORT)),
        llm_metrics=bool(options.get(CONF_LLM_METRICS, DEFAULT_LLM_METRICS)),
        console_metrics=bool(options.get(CONF_CONSOLE_METRICS, DEFAULT_CONSOLE_METRICS)),
        api_key=options.get(CONF_PS5LM_API_KEY, ""),
    )
    coordinator = PS5Coordinator(hass, entry, client, int(options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
                                 int(options.get(CONF_CONSOLE_INTERVAL, DEFAULT_CONSOLE_INTERVAL)),
                                 options.get(CONF_PS5SD_API_KEY, ""), options.get(CONF_PS5SD_API_URL, ""))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = PS5Data(coordinator)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _options_updated(hass: HomeAssistant, entry: PS5ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PS5ConfigEntry) -> bool:
    coordinator = entry.runtime_data.coordinator
    coordinator.unloading = True
    unloaded = False
    try:
        await coordinator.ps5sd_events.stop()
        await coordinator._cancel_pending_start()
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        return unloaded
    finally:
        if not unloaded:
            coordinator.unloading = False
