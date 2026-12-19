"""The one Envoy listener client the Python watches share.

Eight watches each carried a copy of this class -- four variants, 619 lines, every one
documented as resolving the listener "the way scripts/envoy resolves it". This is that one
copy. `scripts/envoy` stays the command-line client and is unchanged: it is what a shell, and
a script that sends one message and exits, should still use. This is for a watch that already
speaks HTTP in-process and would otherwise fork a process per message.

Resolution follows `scripts/envoy`, which follows Legion's envoy-client: the `envoy` section of
the envoy.json at ENVOY_CONFIG_FILE, else ${XDG_CONFIG_HOME:-~/.config}/legion/envoy.json.
ENVOY_URL and ENVOY_TOKEN override that section's `url` and `token`. A token starting with `!`
is a command, run through /bin/sh for at most 10 s with neither of its streams ever printed and
its stdout taken as the token; a command that fails leaves no token rather than a wrong one.
`"enabled": false` raises SystemExit, so a caller never sends to a listener the file disowns.

With no token, each request carries the machine's broker credential instead, minted for that one
request by `dispatch envoy-credential` (`credential` below), as `scripts/envoy` does. A watch
runs as a systemd unit, whose environment holds only what its unit file sets, so the broker route
is read from this machine's route file first (agent-secrets/machine-route.sh). A machine that
holds no credential sends as before and says so once on stderr; a credential that exists and
cannot be minted sends nothing, and the caller's log says why, because a message the hub will
refuse is worse than one the caller knows it did not send.

This resolves less than `scripts/envoy` does: no named-profile `PI_CODING_AGENT_DIR`, no Claude
Code `CLAUDE_CONFIG_DIR`, no `OPENCODE_CONFIG_DIR`, and no ENVOY_TOKEN_FILE. Every caller is a
systemd-driven watch with none of those set, and that is exactly what each copy of the class
already did; a caller that needs the full rule should run `scripts/envoy`.

A caller gives its own logger, since each watch writes its progress its own way:

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import envoy_client

    class Envoy(envoy_client.Envoy):
        def __init__(self, timeout: float = 8.0) -> None:
            super().__init__(timeout=timeout, log=log)

`log` is called with one string whenever a send or publish did not answer 200, and with nothing
else. The one other thing this module prints is the single line on stderr that says a request
carries no credential, because a watch's silence about that is how 807 untokened messages
reached the hub in a day unnoticed (dispatch://INFRA-7414). `log=None` says nothing.

Tests: python3 -m pytest scripts/tests/test_envoy_client.py scripts/tests/test_envoy_client_credential.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path


DEFAULT_ENVOY_URL = "http://127.0.0.1:9020"
TOKEN_COMMAND_TIMEOUT = 10.0
# A trade at the broker, over the network, with a signed proof: longer than a token command.
CREDENTIAL_TIMEOUT = 20.0
DOTFILES = Path(__file__).resolve().parents[1]
# This machine's broker route, printed by the one reader of it (agent-secrets/machine-route.sh:
# ~/.config/agent-secrets/env.local, else /etc/profile.d/agent-secrets.sh, which only a login
# shell reads), with the broker's own URL rule (agent-secrets/broker-url.sh) ahead of it. Its
# first line for a name wins, and the caller keeps every value it already has.
BROKER_ROUTE_PROGRAM = r"""
dotfiles="$1"
if [ -f "$dotfiles/agent-secrets/broker.env" ]; then
    DOTFILES_DIR="$dotfiles"
    export DOTFILES_DIR
    . "$dotfiles/agent-secrets/broker-url.sh" || exit 0
    [ -z "${AGENT_SECRETS_URL:-}" ] || printf 'AGENT_SECRETS_URL=%s\n' "$AGENT_SECRETS_URL"
fi
. "$dotfiles/agent-secrets/machine-route.sh" || exit 0
machine_broker_route
"""


class Envoy:
    """The listener this machine's sessions use, resolved the way scripts/envoy resolves it."""

    def __init__(self, timeout: float = 8.0, log: Callable[[str], None] | None = None) -> None:
        self.log: Callable[[str], None] = log or (lambda _message: None)
        path = os.environ.get("ENVOY_CONFIG_FILE") or str(
            Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "legion/envoy.json"
        )
        config: dict = {}
        try:
            config = json.loads(Path(path).read_text()).get("envoy") or {}
        except (OSError, ValueError):
            config = {}
        if config.get("enabled") is False:
            raise SystemExit(f"{path} sets envoy.enabled to false: Envoy is off")
        self.url = (os.environ.get("ENVOY_URL") or config.get("url") or DEFAULT_ENVOY_URL).rstrip("/")
        self.timeout = timeout
        self.token = bearer(os.environ.get("ENVOY_TOKEN") or config.get("token") or "")
        # The session a credential is traded under: the caller's own, where a watch runs inside
        # one. A systemd unit names none, and that trade is this machine's own identity.
        self.session: str = (
            os.environ.get("OMP_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
        )
        self.credential_command: str = os.environ.get("ENVOY_CREDENTIAL_COMMAND") or str(
            DOTFILES / "shims" / "dispatch"
        )
        # Read on the first request that needs it, not here: a watch that says nothing all day
        # pays nothing for the route.
        self._route: dict[str, str] | None = None
        self._said_no_credential = False

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        else:
            minted, refused = self.credential(method, self.url + path)
            if refused:
                return 0, {"error": refused}
            for name, value in minted:
                request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as answer:
                raw = answer.read().decode() or "{}"
                return answer.status, json.loads(raw)
        except urllib.error.HTTPError as error:
            raw = error.read().decode() or "{}"
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, {"error": raw.strip()}
        except (TimeoutError, urllib.error.URLError, ValueError, OSError) as error:
            return 0, {"error": str(error)}

    def route(self) -> dict[str, str]:
        """What this machine's route file adds to the credential command's environment.

        Nothing, when this process already names an identity to prove: a value it holds wins,
        whoever gave it. Read once per client.
        """
        if self._route is None:
            self._route = {}
            if not os.environ.get("AGENT_SECRETS_MACHINE_IDENTITY"):
                try:
                    done = subprocess.run(
                        ["bash", "-c", BROKER_ROUTE_PROGRAM, "_", str(DOTFILES)],
                        capture_output=True,
                        text=True,
                        timeout=TOKEN_COMMAND_TIMEOUT,
                        stdin=subprocess.DEVNULL,
                    )
                except (OSError, subprocess.SubprocessError):
                    return self._route
                if done.returncode == 0:
                    for line in done.stdout.splitlines():
                        name, sep, value = line.partition("=")
                        if sep and name not in self._route and not os.environ.get(name):
                            self._route[name] = value
        return self._route

    def credential(self, method: str, url: str) -> tuple[list[tuple[str, str]], str]:
        """The header lines this request carries, and why it may not be sent.

        `dispatch envoy-credential --method <METHOD> --url <URL> [--session <ID>]` mints a proof
        bound to this method and this URL, so it is asked once per request:
          exit 0  its header lines are the request's, and the reason is empty;
          exit 3  this machine holds no credential at all: no headers, no reason, and one line
                  on stderr the first time, since a watch that says nothing about it is how an
                  untokened send goes unnoticed;
          other   a credential exists and could not be minted, or the command was called wrongly:
                  the reason is returned and the caller sends nothing.
        Neither stream is printed beyond that one line: the headers hold a token.
        """
        command = [self.credential_command, "envoy-credential", "--method", method, "--url", url]
        if self.session:
            command += ["--session", self.session]
        try:
            done = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=CREDENTIAL_TIMEOUT,
                stdin=subprocess.DEVNULL,
                env={**os.environ, **self.route()},
            )
        except (OSError, subprocess.SubprocessError) as error:
            return [], f"the credential for {method} {url} could not be minted: {error}"
        why = next((line for line in done.stderr.splitlines() if line.strip()), "")
        if done.returncode == 3:
            if not self._said_no_credential:
                self._said_no_credential = True
                print(
                    f"envoy_client: {method} {url} carries no credential: "
                    f"{why or 'this machine holds none'}",
                    file=sys.stderr,
                )
            return [], ""
        if done.returncode != 0:
            return [], (
                f"the credential for {method} {url} could not be minted: envoy-credential exited "
                f"{done.returncode}: {why}; nothing was sent"
            )
        headers: list[tuple[str, str]] = []
        for line in done.stdout.splitlines():
            if not line.strip():
                continue
            name, sep, value = line.partition(":")
            if not sep or not name.strip():
                return [], f"the credential for {method} {url} is not header lines; nothing was sent"
            headers.append((name.strip(), value.strip()))
        if not headers:
            return [], f"the credential for {method} {url} is empty; nothing was sent"
        return headers, ""

    def send(self, session_id: str, message: str) -> bool:
        status, body = self.request(
            "POST",
            "/v1/messages/send",
            {"target_session": session_id, "message": message, "source": "envoy"},
        )
        if status != 200:
            self.log(f"  send to {session_id} failed: {status} {body}")
        return status == 200

    def publish(self, topic: str, message: str) -> bool:
        return self.publish_status(topic, message) == 200

    def publish_status(self, topic: str, message: str) -> int:
        """The listener's answer to a publish, 0 when none came. 200 is a session that took it;
        202 is a role no live session holds, which the listener keeps for the role's next holder
        for one hour, so nobody has the message now though nothing refused it."""
        status, body = self.request(
            "POST",
            "/v1/messages/publish",
            {"topic": topic, "message": message, "source": "envoy"},
        )
        if status == 202:
            self.log(f"  publish to {topic}: no live session holds the role (202), so nobody has it now;"
                     " the listener keeps it for the role's next holder, and nothing refused it")
        elif status != 200:
            self.log(f"  publish to {topic} failed: {status} {body}")
        return status


def bearer(token: str) -> str:
    """The bearer an envoy.json `token` or ENVOY_TOKEN names, running a `!` command for it.

    Neither of the command's streams is ever printed: the token is on one of them. A command
    that fails, times out or cannot start leaves no token, so the request goes out unauthorized
    and Envoy refuses it, rather than carrying a wrong one.
    """
    if not token.startswith("!"):
        return token
    try:
        done = subprocess.run(
            ["/bin/sh", "-c", token[1:]],
            capture_output=True,
            text=True,
            timeout=TOKEN_COMMAND_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""
