"""Local HTTP fixtures for scripts that invoke the pinned Envoy CLI."""

from __future__ import annotations

import http.server
import json
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import override
from urllib.parse import parse_qs

MINTED = "fixture-envoy-access-token"


def envoy_executable() -> str:
    binary = shutil.which("envoy")
    assert binary, "install the pinned Envoy binary before running the caller tests"
    return binary


def envoy_cli_env(directory: Path, url: str) -> dict[str, str]:
    return {
        "ENVOY_URL": url,
        "ENVOY_CONFIG_FILE": str(directory / "no-envoy.json"),
        "ENVOY_TOKEN": "",
        "ENVOY_TOKEN_FILE": "",
        "ENVOY_AGENT_SOCKET": "",
        "ENVOY_LAUNCHER_SOCKET": "",
        "AGENT_SECRETS_MACHINE_IDENTITY": "",
        "AGENT_SECRETS_MACHINE_TOKEN_FILE": "",
        "AGENT_SECRETS_URL": "",
    }


class Broker:
    """Record every Envoy token exchange and accept or refuse each one in order."""

    def __init__(self, directory: Path, plan: list[int], after: int = 0) -> None:
        self.sessions: list[str] = []
        sessions = self.sessions
        projected = directory / "projected-token"
        projected.write_text("fixture.projected.token\n", encoding="utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if (self.path != "/v1/oauth/token" or form.get("subject_token") != ["fixture.projected.token"]
                        or not self.headers.get("DPoP")):
                    self.send_error(400)
                    return
                call = len(sessions)
                sessions.append(form.get("session", [""])[0])
                refused = plan[call] if call < len(plan) else after
                self.send_response(400 if refused else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                answer = ({"error": "invalid_grant"} if refused else
                          {"access_token": MINTED, "token_type": "DPoP", "expires_in": 3600})
                self.wfile.write(json.dumps(answer).encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env: dict[str, str] = {
            "AGENT_SECRETS_MACHINE_IDENTITY": "kubernetes",
            "AGENT_SECRETS_MACHINE_TOKEN_FILE": str(projected),
            "AGENT_SECRETS_URL": f"http://127.0.0.1:{self.server.server_port}",
        }

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Listener:
    """An Envoy listener on 127.0.0.1 that records each POST's path and JSON body (posts) and its
    Authorization and DPoP headers (auth, proofs), and answers CODES[path], 200 by default. It
    records each GET's path (gets) and answers the Nth GET with SESSIONS(N): a list is the session
    list (200), a string an error answer (503, the string its body); no session by default."""

    def __init__(
        self,
        codes: dict[str, int] | None = None,
        sessions: Callable[[int], list[dict[str, object]] | str] | None = None,
    ) -> None:
        self.codes: dict[str, int] = codes or {}
        self.sessions: Callable[[int], list[dict[str, object]] | str] = sessions or (lambda _: [])
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.gets: list[str] = []
        self.auth: list[str] = []
        self.proofs: list[str] = []
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                listener.gets.append(self.path)
                answer = listener.sessions(len(listener.gets))
                if isinstance(answer, str):
                    code, kind, body = 503, "text/plain", answer.encode()
                else:
                    code, kind, body = 200, "application/json", json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                if not isinstance(answer, str):
                    self.send_header("Envoy-Total", str(len(answer)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                body: dict[str, str] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                listener.posts.append((self.path, body))
                listener.auth.append(self.headers.get("Authorization", ""))
                listener.proofs.append(self.headers.get("DPoP", ""))
                status = listener.codes.get(self.path, 200)
                answer = json.dumps({"event_id": "fixture-event", "recipient": body.get("target_session"),
                                     "topic": body.get("topic", ""), "state": "connected"}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                _ = self.wfile.write(answer)

            @override
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server: http.server.ThreadingHTTPServer = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url: str = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
