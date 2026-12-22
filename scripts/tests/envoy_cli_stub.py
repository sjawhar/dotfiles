"""Stand-ins for the tests of a script that reaches Envoy through scripts/envoy: the
`dispatch envoy-credential` the CLI asks for each request's credential (ENVOY_CREDENTIAL_COMMAND),
and a listener that records what each request carried.

The credential command answers as the contract in scripts/envoy says: exit 0 with the request's
header lines (`Authorization: DPoP <token>` and `DPoP: <proof>`), exit 3 for a machine that holds no
credential at all, and any other exit for a credential that exists and could not be minted, each
with a reason on stderr. STUB_CREDENTIAL_EXIT picks the exit (0 by default), STUB_CREDENTIAL_TOKEN
the token (MINTED by default) and STUB_CREDENTIAL_REASON the reason a call that could not mint gives
(NOT_MINTED by default). Each call is one broker trade: where STUB_CREDENTIAL_LOG names a file, each
call adds a line to it with the request's method and the session name the trade goes under
(AGENT_SECRETS_SESSION), and STUB_CREDENTIAL_PLAN, a list of exits one word a call, picks the exit of
each of the first calls; each later call exits as STUB_CREDENTIAL_EXIT says. Nothing here is a
credential.

As a library: `envoy_cli_env(directory, url, name)` writes the credential command into DIRECTORY and
returns the settings that send scripts/envoy's requests to the listener at URL with its credential;
`Listener(codes, sessions)` is such a listener.
"""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import override

ENVOY_CLI = Path(__file__).resolve().parents[2] / "scripts" / "envoy"
MINTED = "t0k-minted-for-this-request"
PROOF = "pr00f-bound-to-this-request"
NO_CREDENTIAL = "no credential: this machine has no broker route and no bearer"
NOT_MINTED = "the broker refused the trade"
STUB = f"""#!/bin/bash
code="${{STUB_CREDENTIAL_EXIT:-0}}"
if [ -n "${{STUB_CREDENTIAL_LOG:-}}" ]; then
    printf '%s %s\\n' "$3" "${{AGENT_SECRETS_SESSION-<unset>}}" >>"$STUB_CREDENTIAL_LOG"
    read -r -a plan <<<"${{STUB_CREDENTIAL_PLAN:-}}"
    call="$(wc -l <"$STUB_CREDENTIAL_LOG")"
    if [ "$call" -le "${{#plan[@]}}" ]; then
        code="${{plan[call - 1]}}"
    fi
fi
case "$code" in
    0) printf 'Authorization: DPoP %s\\nDPoP: {PROOF}\\n' "${{STUB_CREDENTIAL_TOKEN:-{MINTED}}}" ;;
    3) echo "dispatch envoy-credential: {NO_CREDENTIAL}" >&2 ;;
    *) echo "dispatch envoy-credential: ${{STUB_CREDENTIAL_REASON:-{NOT_MINTED}}}" >&2 ;;
esac
exit "$code"
"""


def envoy_cli_env(directory: Path, url: str, name: str = "dispatch") -> dict[str, str]:
    """The credential command written into DIRECTORY as NAME (`dispatch` by default), and the settings
    that send scripts/envoy's requests to URL with its credential. No envoy.json, bearer or broker route
    of this machine's is read: ENVOY_CONFIG_FILE and the two route files (agent-secrets/machine-route.sh)
    name paths that do not exist, and ENVOY_TOKEN and ENVOY_TOKEN_FILE are empty, which the CLI takes as
    unset."""
    stub = directory / name
    _ = stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    return {
        "ENVOY_URL": url,
        "ENVOY_CREDENTIAL_COMMAND": str(stub),
        "ENVOY_CONFIG_FILE": str(directory / "no-envoy.json"),
        "ENVOY_TOKEN": "",
        "ENVOY_TOKEN_FILE": "",
        "DOTFILES_AGENT_SECRETS_PROFILE": str(directory / "no-profile"),
        "DOTFILES_AGENT_SECRETS_ENV_LOCAL": str(directory / "no-env-local"),
    }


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
            def do_GET(self) -> None:  # noqa: N802 (the http.server name)
                listener.gets.append(self.path)
                answer = listener.sessions(len(listener.gets))
                if isinstance(answer, str):
                    code, kind, body = 503, "text/plain", answer.encode()
                else:
                    code, kind, body = 200, "application/json", json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802 (the http.server name)
                body: dict[str, str] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                listener.posts.append((self.path, body))
                listener.auth.append(self.headers.get("Authorization", ""))
                listener.proofs.append(self.headers.get("DPoP", ""))
                self.send_response(listener.codes.get(self.path, 200))
                self.send_header("Content-Length", "0")
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (the http.server name)
                pass

        self.server: http.server.ThreadingHTTPServer = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url: str = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
