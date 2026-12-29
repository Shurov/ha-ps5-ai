"""Synthetic v1 HTTP payload contracts; no console access is performed."""

import io
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from homeassistant.const import PERCENTAGE

from custom_components.ps5_launcher.metrics import parse_prometheus
from custom_components.ps5_launcher.ps5client import PS5Error
from custom_components.ps5_launcher.ps5sd import MODELS_PATH, PS5SDClient
from custom_components.ps5_launcher.sensor import METRICS, PS5MetricSensor
from .test_select import make_select

FIXTURES = Path(__file__).parent / "fixtures" / "ps5sd" / "v1"


def payload(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8-sig"))


def test_library_jobs_and_console_contract(monkeypatch):
    routes = {MODELS_PATH: payload("models"), "/ps5sd/v1/jobs": payload("jobs"),
              "/ps5sd/v1/app/console": payload("console")}

    def urlopen(request, timeout):
        assert request.get_header("Authorization") == "Bearer 12345678"
        assert request.full_url.startswith("http://192.0.2.10:7860")
        return io.BytesIO(json.dumps(routes[request.full_url.removeprefix("http://192.0.2.10:7860")]).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    client = PS5SDClient("192.0.2.10", "1234-5678")
    library = client.library()
    assert library.models == {"FLUX": "flux"}
    assert library.loaded_label == "FLUX" and library.family == "flux"
    assert client.job_counts() == (1, 1)
    assert client.activity() == (True, {"cpu_temp": 45, "soc_temp_max": 49, "fan_pct": 18.6, "fan_mode": "auto"})


def test_auth_backoff_uses_public_endpoint(monkeypatch):
    client = PS5SDClient("192.0.2.10", "bad")
    calls = []
    def request(path, data=None, *, authenticated=True):
        calls.append((path, authenticated))
        if path == MODELS_PATH:
            raise HTTPError(path, 401, "denied", {}, None)
        return payload("auth")
    monkeypatch.setattr(client, "_request", request)
    assert client.library().authorized is False
    assert client.library().authorized is False
    assert calls == [(MODELS_PATH, True), ("/ps5sd/v1/auth", False)]


@pytest.mark.parametrize("data", [None, [], {}, {"models": None}, {"models": {}}])
def test_unsupported_library_schema_is_unavailable(monkeypatch, data):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", lambda *a, **k: data)
    assert client.library() is None


def test_malformed_model_entries_are_ignored(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    data = {"models": [None, {}, {"id": 4}, {"id": "bad", "format": "unknown"},
                       {"id": "good", "new_field": True}]}
    monkeypatch.setattr(client, "_request", lambda *a, **k: data)
    assert client.library().models == {"good": "good"}


@pytest.mark.parametrize("jobs", [None, {}, {"jobs": [None]}, {"jobs": [{"status": "future"}]}])
def test_unknown_job_schema_is_not_reported_idle(monkeypatch, jobs):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", lambda *a, **k: jobs)
    assert client.job_counts() is None


def test_switch_waits_for_confirmed_loaded_id(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    responses = iter([{}, payload("model_switching"), payload("models")])
    calls = []
    def request(path, data=None, **kwargs):
        calls.append((path, data))
        return next(responses)
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.time.sleep", lambda _: None)
    client.switch_model("flux")
    assert calls == [(f"{MODELS_PATH}/active", {"id": "flux"}), (MODELS_PATH, None), (MODELS_PATH, None)]


def test_switch_failure_fixture(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    responses = iter([{}, payload("model_failure")])
    monkeypatch.setattr(client, "_request", lambda *a, **k: next(responses))
    with pytest.raises(PS5Error, match="Out of memory"):
        client.switch_model("flux")


@pytest.mark.parametrize("fan", [-0.1, 1.1, True, "0.5", float("nan"), float("inf")])
def test_invalid_fan_values_are_not_published(fan):
    assert "fan_pct" not in PS5SDClient._console_values({"now": {"fan": fan}})


def test_nonfinite_prometheus_samples_are_ignored(client, monkeypatch):
    assert parse_prometheus("a NaN\nb +Inf\nc -Inf\nd 12\n") == {"d": [({}, 12.0)]}
    monkeypatch.setattr(client, "_get_text", lambda *a: "ps5_fan_duty_ratio 2\nps5_uptime_seconds NaN\n")
    assert "fan_pct" not in client.fetch_metrics(True, False)
    assert "uptime_s" not in client.fetch_metrics(True, False)


def test_fan_sensor_keeps_unique_id_and_uses_percent():
    coordinator = make_select([]).coordinator
    description = next(d for d in METRICS if d.key == "fan_pct")
    sensor = PS5MetricSensor(coordinator, description)
    assert sensor.unique_id.endswith("_fan_pct")
    assert sensor.name == "Fan duty cycle"
    assert sensor.native_unit_of_measurement == PERCENTAGE
