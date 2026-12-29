"""Blocking client for PS5SD's title-local model API."""

from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

from .ps5client import PS5Error, PS5Interrupted

MODELS_PATH = "/ps5sd/v1/app/models"
SWITCH_TIMEOUT = 420


@dataclass
class PS5SDLibrary:
    """A snapshot of the installed, loadable models and current selection."""

    models: dict[str, str] = field(default_factory=dict)  # display label -> API id
    loaded: str | None = None
    switching: bool = False
    error: str | None = None
    active: str | None = None
    standby: bool = False
    family: str | None = None
    authorized: bool = True

    @property
    def loaded_label(self) -> str | None:
        return self.label_for(self.loaded)

    def label_for(self, model_id: str | None) -> str | None:
        return next((label for label, value in self.models.items() if value == model_id), model_id)


def validate_base_url(url: str) -> str:
    """Normalize an HTTP(S) base URL without credentials, query, or fragment."""
    url = url.strip().rstrip("/")
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or parsed.port == 0):
            raise ValueError
    except ValueError as err:
        raise ValueError("Invalid PS5SD API URL") from err
    return url


class PS5SDClient:
    def __init__(self, host: str, api_key: str = "", base_url: str = "") -> None:
        authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self.base_url = validate_base_url(base_url) or f"http://{authority}:7860"
        self.ready_url = f"{self.base_url}/ps5sd/v1/auth"
        self.api_key = api_key.replace(" ", "").replace("-", "")
        self._auth_retry_at = 0.0
        self._auth_error: str | None = None

    def _request(self, path: str, data: dict | None = None, *, authenticated: bool = True) -> dict:
        headers = {"Accept": "application/json"}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers)
        if authenticated and self.api_key:
            request.add_unredirected_header("Authorization", f"Bearer {self.api_key}")
        with urllib.request.urlopen(request, timeout=3) as response:  # noqa: S310 (configured console)
            return json.load(response)

    def library(self) -> PS5SDLibrary | None:
        """Return None if PS5SD is unreachable. A locked app is still running."""
        if self._auth_error and time.monotonic() < self._auth_retry_at:
            # The public auth endpoint lets us detect an app switch without resending the rejected key.
            try:
                status = self._request("/ps5sd/v1/auth", authenticated=False)
            except (OSError, ValueError):
                return None
            if not isinstance(status, dict) or "required" not in status:
                return None
            if status["required"]:
                return PS5SDLibrary(error=self._auth_error, authorized=False)
        try:
            data = self._request(MODELS_PATH)
        except urllib.error.HTTPError as err:
            if err.code not in (401, 403, 429):
                return None
            if err.code == 429:
                try:
                    delay = max(1, int(err.headers.get("Retry-After", "")))
                except (TypeError, ValueError):
                    delay = 60
                self._auth_error = "PS5SD API access is rate limited; check the API key"
            else:
                delay = 300
                self._auth_error = "Check the PS5SD API key in the integration options"
            self._auth_retry_at = time.monotonic() + delay
            return PS5SDLibrary(error=self._auth_error, authorized=False)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return None

        self._auth_error = None
        self._auth_retry_at = 0.0
        loaded = data.get("loaded") or None
        entries = [
            (model.get("name") or model["id"], model["id"])
            for model in data["models"]
            if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"]
            and (not model.get("name") or isinstance(model["name"], str))
            and (model["id"] == loaded or not model.get("missing"))
            and model.get("kind") != "part"
            and not model.get("part")
            and (model.get("format") is None or isinstance(model.get("format"), dict))
            and (model.get("format") or {}).get("loads") is not False
        ]
        # Reserve literal names and the fallback for a loaded ID absent from the library.
        # Generated labels must not shadow either, including adversarial names.
        entries = sorted(entries, key=lambda entry: (entry[0].casefold(), entry[0], entry[1]))
        entries = list({model_id: (name, model_id) for name, model_id in reversed(entries)}.values())
        entries.sort(key=lambda entry: (entry[0].casefold(), entry[0], entry[1]))
        names = Counter(name for name, _ in entries)
        reserved = set(names)
        missing_loaded = isinstance(loaded, str) and loaded not in {model_id for _, model_id in entries}
        if missing_loaded:
            reserved.add(loaded)
        models = {}
        for name, model_id in entries:
            label = name
            if names[name] > 1 or (missing_loaded and name == loaded):
                base = f"{name} ({model_id})"
                label = base
                suffix = 2
                while label in reserved or label in models:
                    label = f"{base} [{suffix}]"
                    suffix += 1
            models[label] = model_id
        error = data.get("load_error")
        message = error.get("message") if isinstance(error, dict) else None
        family = next(
            (model.get("family") for model in data["models"] if loaded and isinstance(model, dict)
             and model.get("id") == loaded),
            None,
        )
        return PS5SDLibrary(
            models, loaded, bool(data.get("switching")), message,
            active=data.get("active") or None, standby=bool(data.get("standby")), family=family or None,
        )

    def wait_for_model(self, cancel: threading.Event, timeout: float = SWITCH_TIMEOUT) -> None:
        """Wait for an authenticated, loaded model, or report a concrete failure."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel.is_set():
                raise PS5Interrupted("the model wait was cancelled")
            library = self.library()
            if library is not None:
                if not library.authorized:
                    raise PS5Error(library.error or "PS5SD authentication failed")
                if library.error:
                    raise PS5Error(f"PS5SD model load failed: {library.error}")
                if library.standby and not library.switching:
                    raise PS5Error("PS5SD is in standby; select a model first")
                if library.loaded and not library.switching and not library.standby:
                    return
            if cancel.wait(3):
                raise PS5Interrupted("the model wait was cancelled")
        raise PS5Error("PS5SD model did not become ready before timeout")

    def job_counts(self) -> tuple[int, int] | None:
        """Return queued and generating async job counts without retaining job metadata."""
        data = self._telemetry("/ps5sd/v1/jobs")
        jobs = data.get("jobs") if data else None
        if not isinstance(jobs, list) or not all(
            isinstance(job, dict) and job.get("status") in ("queued", "generating", "completed", "failed", "cancelled")
            for job in jobs
        ):
            return None
        return (
            sum(job.get("status") == "queued" for job in jobs),
            sum(job.get("status") == "generating" for job in jobs),
        )

    def activity(self) -> tuple[bool | None, dict[str, float | str]]:
        """Return recent job-load evidence and PS5SD's own console readings."""
        data = self._telemetry("/ps5sd/v1/app/console") or {}
        now = data.get("now")
        load = now.get("job") if isinstance(now, dict) else None
        busy = None
        if type(load) in (int, float) and math.isfinite(load) and 0 <= load <= 1:
            busy = load > 0
        return busy, self._console_values(data)

    def console_metrics(self) -> dict[str, float | str]:
        """Read current measurements only. PS5SD includes history in the same response."""
        data = self._telemetry("/ps5sd/v1/app/console") or {}
        return self._console_values(data)

    @staticmethod
    def _console_values(data: dict) -> dict[str, float | str]:
        now = data.get("now")
        metrics: dict[str, float | str] = {}
        if isinstance(now, dict):
            for source, key, scale in (
                ("cpu_c", "cpu_temp", 1), ("soc_c", "soc_temp_max", 1),
                ("fan", "fan_pct", 100),
            ):
                value = now.get(source)
                if (type(value) in (float, int) and math.isfinite(value)
                        and (source != "fan" or 0 <= value <= 1)):
                    metrics[key] = round(value * scale, 1)
        fan = data.get("fan_control")
        if isinstance(fan, dict) and isinstance(fan.get("mode"), str):
            metrics["fan_mode"] = fan["mode"]
        return metrics

    def _telemetry(self, path: str) -> dict | None:
        try:
            data = self._request(path)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def switch_model(self, model_id: str, cancel: threading.Event | None = None) -> None:
        """Change models in PS5SD and wait for confirmation that the requested model loaded."""
        def check_cancelled() -> None:
            if cancel is not None and cancel.is_set():
                raise PS5Interrupted("Stopped waiting for the PS5SD model switch; the backend may still be loading")

        check_cancelled()
        try:
            self._request(f"{MODELS_PATH}/active", {"id": model_id})
        except urllib.error.HTTPError as err:
            raise PS5Error(f"PS5SD refused to switch models (HTTP {err.code})") from err
        except (OSError, ValueError) as err:
            raise PS5Error("PS5SD did not accept the model switch") from err

        deadline = time.monotonic() + SWITCH_TIMEOUT
        while time.monotonic() < deadline:
            check_cancelled()
            library = self.library()
            check_cancelled()
            if library and not library.switching:
                if library.error:
                    raise PS5Error(library.error)
                if library.loaded == model_id:
                    return
            if cancel is None:
                time.sleep(2)
            else:
                cancel.wait(min(2, max(0, deadline - time.monotonic())))
        check_cancelled()
        raise PS5Error(f"PS5SD did not confirm that {model_id} loaded")
