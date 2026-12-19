"""Stand-ins for the tests of a script that reaches Envoy through scripts/envoy: the
`dispatch envoy-credential` the CLI asks for each request's credential (ENVOY_CREDENTIAL_COMMAND),
and a listener that records what each request carried.

The credential command answers as the contract in scripts/envoy says: exit 0 with the request's
header lines (`Authorization: DPoP <token>` and `DPoP: <proof>`), exit 3 for a machine that holds no
credential at all, and any other exit for a credential that exists and could not be minted, each
with a reason on stderr. STUB_CREDENTIAL_EXIT picks the exit (0 by default) and
STUB_CREDENTIAL_TOKEN the token (MINTED by default). Nothing here is a credential.

As a library: `envoy_cli_env(directory, url)` writes the credential command into DIRECTORY and
returns the settings that send scripts/envoy's requests to the listener at URL with its credential;
`Listener(codes, held)` is such a listener for POSTs. With HELD, it is a hub that holds those roles:
it answers a publish to a role it holds 200, and a publish to any other topic 202 with KEPT, as the
real listener keeps a role message no live session holds for the role's next holder.
"""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path
from typing import override

ENVOY_CLI = Path(__file__).resolve().parents[2] / "scripts" / "envoy"
MINTED = "t0k-minted-for-this-request"
PROOF = "pr00f-bound-to-this-request"
NO_CREDENTIAL = "no credential: this machine has no broker route and no bearer"
NOT_MINTED = "the broker refused the trade"
# The real listener's answer to a role publish no live session holds: 202, and this body.
KEPT = b'{"event_id":"e1","kept":true,"kept_reason":"unclaimed","kept_until":1}'
STUB = f"""#!/bin/bash
case "${{STUB_CREDENTIAL_EXIT:-0}}" in
    0) printf 'Authorization: DPoP %s\\nDPoP: {PROOF}\\n' "${{STUB_CREDENTIAL_TOKEN:-{MINTED}}}" ;;
    3) echo "dispatch envoy-credential: {NO_CREDENTIAL}" >&2 ;;
    *) echo "dispatch envoy-credential: {NOT_MINTED}" >&2 ;;
esac
exit "${{STUB_CREDENTIAL_EXIT:-0}}"
"""


def envoy_cli_env(directory: Path, url: str) -> dict[str, str]:
    """The credential command written into DIRECTORY as `dispatch`, and the settings that send
    scripts/envoy's requests to URL with its credential. No envoy.json, bearer or broker route of this
    machine's is read: ENVOY_CONFIG_FILE and the two route files (agent-secrets/machine-route.sh) name
    paths that do not exist, and ENVOY_TOKEN and ENVOY_TOKEN_FILE are empty, which the CLI takes as
    unset."""
    stub = directory / "dispatch"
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


def answer(path: str, body: dict[str, str], codes: dict[str, int], held: set[str] | None) -> int:
    """The status a stand-in listener answers a POST to PATH with BODY: CODES[PATH], 200 by default;
    with HELD, a publish is answered 200 when its topic is a role HELD names, and 202 otherwise."""
    if held is not None and path == "/v1/messages/publish":
        return 200 if body.get("topic") in held else 202
    return codes.get(path, 200)


class Listener:
    """An Envoy listener on 127.0.0.1 that records each POST's path and JSON body (posts) and its
    Authorization and DPoP headers (auth, proofs), and answers it as `answer` says, with KEPT as the
    body of a 202."""

    def __init__(self, codes: dict[str, int] | None = None, held: set[str] | None = None) -> None:
        self.codes: dict[str, int] = codes or {}
        self.held: set[str] | None = held
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.auth: list[str] = []
        self.proofs: list[str] = []
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (the http.server name)
                body: dict[str, str] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                listener.posts.append((self.path, body))
                listener.auth.append(self.headers.get("Authorization", ""))
                listener.proofs.append(self.headers.get("DPoP", ""))
                code = answer(self.path, body, listener.codes, listener.held)
                reply = KEPT if code == 202 else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                _ = self.wfile.write(reply)

            @override
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (the http.server name)
                pass

        self.server: http.server.ThreadingHTTPServer = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url: str = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
