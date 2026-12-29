"""PS5LM authentication contract and credential boundaries."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from custom_components.ps5_launcher.ps5client import PS5Client, PS5Error
from .conftest import MORNING, REGIST_KEY, PROPS


@pytest.fixture
def server():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/health":
                self.send_response(200)
            elif self.path == "/props" and self.headers.get("Authorization") == "Bearer valid":
                self.send_response(200)
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/leak")
            else:
                self.send_response(401)
            self.end_headers()
            if self.path == "/props":
                self.wfile.write(PROPS.encode())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}", seen
    httpd.shutdown()
    httpd.server_close()
    thread.join()


@pytest.mark.parametrize(("key", "authorized"), [("valid", True), ("wrong", False), ("", False)])
def test_public_health_and_protected_props(server, key, authorized, monkeypatch):
    base, seen = server
    client = PS5Client("127.0.0.1", REGIST_KEY, MORNING, "PPSA99575", ready_url=base + "/health", api_key=key)
    monkeypatch.setattr(client, "fleet_worker", lambda *a, **k: None)
    assert client.is_ready()
    data = client.fetch_metrics(True, True, False)
    assert ("model" in data) is authorized
    assert client.auth_denied is not authorized
    assert next(auth for path, auth in seen if path == "/props") == (f"Bearer {key}" if key else None)


def test_credentials_never_follow_redirect_or_go_to_override(server):
    base, seen = server
    client = PS5Client("127.0.0.1", REGIST_KEY, MORNING, "PPSA99575", ready_url=base + "/health", api_key="valid")
    assert client._model_request(base + "/redirect", 3) == 302
    assert client._ready_http(base + "/other", client.title_id) == 401
    assert not any(path == "/leak" for path, _ in seen)
    assert seen[-1] == ("/other", None)


def test_denial_stops_resume_without_retry(client, monkeypatch):
    monkeypatch.setattr(client, "_http", lambda *args, **kwargs: 401)
    with pytest.raises(PS5Error, match="authentication failed"):
        client._resume_ready(client.ready_url, client.title_id)
