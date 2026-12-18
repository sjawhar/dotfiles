#!/usr/bin/env python3
"""scripts/envoy reads its listener and bearer from the envoy.json a command reads.

The file is the one Legion's envoy-client picks for a script: ENVOY_CONFIG_FILE, else a named omp
profile's PI_CODING_AGENT_DIR, else, under Claude Code (CLAUDE_CODE_CHILD_SESSION=1),
CLAUDE_CONFIG_DIR, else OPENCODE_CONFIG_DIR, else ${XDG_CONFIG_HOME:-$HOME/.config}/legion/envoy.json,
and never a checkout's .envoy/envoy.json.
ENVOY_URL overrides envoy.url, a file that sets envoy.enabled false wins over it, and without an
enabled section ENVOY_URL or ENVOY_NATS_URL must be set. The bearer is ENVOY_TOKEN_FILE, else
ENVOY_TOKEN, else the enabled section's envoy.token, which goes only to the listener written
beside it; a `!` token is a command whose output is never printed.

Technique: stub `curl` first on PATH. It records its argv NUL-separated, appends every header
file it is handed with `-H @<file>` to a log (how the script passes the bearer), and answers as
the listener would, so each test reads back the URL called, the bearer sent, and that the bearer
never appeared in an argv. Every environment is built from scratch, so nothing of the session
running the tests leaks in.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
ENVOY = DOTFILES / "scripts" / "envoy"
HOST = "example-host-test"

CURL_STUB = r"""
printf '%s\0' "$@" >>"$CURL_LOG"
prev=""
for a in "$@"; do
    if [ "$prev" = -H ] && [ "${a#@}" != "$a" ]; then cat "${a#@}" >>"$CURL_HEADERS"; fi
    prev="$a"
done
case "$*" in
    */v1/sessions*) cat "$CURL_SESSIONS" ;;
    *) echo '{"ok":true}' ;;
esac
# The status, where the caller asks for it as scripts/envoy's send does (-w '\n%{http_code}').
for a in "$@"; do
    if [ "$a" = '\n%{http_code}' ]; then printf '\n200'; fi
done
"""

# With no bearer the script asks the Dispatch CLI for the request's credential. This fixture is a
# machine that holds none — no bearer and no broker route — so the stub answers as that machine's
# CLI does (exit 3) and the script sends the request as it always did. Without the stub the
# script would ask the real shims/dispatch, whose CLI a checkout does not install.
CREDENTIAL_STUB = r"""
echo "this machine holds no Envoy credential" >&2
exit 3
"""


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class EnvoyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        stub_dir = self.root / "bin"
        stub_dir.mkdir()
        write_stub(stub_dir, "curl", CURL_STUB)
        write_stub(stub_dir, "credential", CREDENTIAL_STUB)
        bun = shutil.which("bun")
        assert bun is not None, "bun is required"
        (stub_dir / "bun").symlink_to(bun)
        self.home = self.root / "home"
        self.home.mkdir()
        self.neutral = self.home / ".config" / "legion" / "envoy.json"
        self.curl_log = self.root / "curl.argv"
        self.headers = self.root / "curl.headers"
        self.sessions = self.root / "sessions.json"
        self.sessions.write_text("[]", encoding="utf-8")
        self.env = {
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "HOME": str(self.home),
            "HOSTNAME": HOST,
            "CURL_LOG": str(self.curl_log),
            "CURL_HEADERS": str(self.headers),
            "CURL_SESSIONS": str(self.sessions),
            "ENVOY_CREDENTIAL_COMMAND": str(stub_dir / "credential"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write(self, path: Path, content: object) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def envoy(self, *args: str, cwd: str | Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ENVOY), *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra},
            cwd=cwd or self.root,
            check=False,
            timeout=30,
        )

    def ps(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return self.envoy("ps", "--json", **extra)

    def called_urls(self) -> list[str]:
        argv = self.curl_log.read_text(encoding="utf-8").split("\0")[:-1] if self.curl_log.exists() else []
        return [a for a in argv if "/v1/" in a]

    def bearers(self) -> list[str]:
        if not self.headers.exists():
            return []
        lines = self.headers.read_text(encoding="utf-8").splitlines()
        return [line.removeprefix("Authorization: Bearer ") for line in lines if line.startswith("Authorization:")]

    def assert_refused(self, result: subprocess.CompletedProcess[str], *needles: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for needle in needles:
            self.assertIn(needle, result.stderr)
        self.assertFalse(self.curl_log.exists(), "nothing may be sent")


class WhichFile(EnvoyCase):
    def test_each_location_in_order(self) -> None:
        places = {
            "handed": self.root / "handed.json",
            "profile": self.root / "omp-profile" / "envoy.json",
            "claude": self.root / "claude" / "envoy.json",
            "opencode": self.root / "opencode" / "envoy.json",
            "xdg": self.root / "xdg" / "legion" / "envoy.json",
            "home": self.neutral,
        }
        for name, path in places.items():
            self.write(path, {"envoy": {"enabled": True, "url": f"http://{name}.test:9020"}})
        env = {
            "ENVOY_CONFIG_FILE": str(places["handed"]),
            "OMP_PROFILE": "work",
            "PI_CODING_AGENT_DIR": str(places["profile"].parent),
            "CLAUDE_CODE_CHILD_SESSION": "1",
            "CLAUDE_CONFIG_DIR": str(places["claude"].parent),
            "OPENCODE_CONFIG_DIR": str(places["opencode"].parent),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
        }
        steps = [
            ("handed", {}),
            ("profile", {"ENVOY_CONFIG_FILE": ""}),
            ("claude", {"OMP_PROFILE": "default"}),
            ("claude", {"OMP_PROFILE": "work", "PI_CODING_AGENT_DIR": ""}),
            ("opencode", {"CLAUDE_CONFIG_DIR": ""}),
            ("xdg", {"OPENCODE_CONFIG_DIR": ""}),
            ("home", {"XDG_CONFIG_HOME": ""}),
        ]
        for name, change in steps:
            env |= change
            with self.subTest(name, change=change):
                path = self.envoy("config-path", **env)
                self.assertEqual(path.returncode, 0, path.stderr)
                self.assertEqual(path.stdout.strip(), str(places[name]))
                self.curl_log.unlink(missing_ok=True)
                result = self.ps(**env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.called_urls(), [f"http://{name}.test:9020/v1/sessions"])

    def test_claude_codes_directory_counts_only_under_claude_code(self) -> None:
        """A shell exports CLAUDE_CONFIG_DIR (Claude Code's docs tell users to), so outside Claude
        Code a command reads the next file in the order; Claude Code sets CLAUDE_CODE_CHILD_SESSION=1
        in every command it runs, and only that value counts."""
        claude = self.root / "claude" / "envoy.json"
        opencode = self.root / "opencode" / "envoy.json"
        for name, path in (("claude", claude), ("opencode", opencode), ("neutral", self.neutral)):
            self.write(path, {"envoy": {"enabled": True, "url": f"http://{name}.test:9020"}})
        base = {"CLAUDE_CONFIG_DIR": str(claude.parent)}
        for expected, extra in (
            (self.neutral, {}),
            (claude, {"CLAUDE_CODE_CHILD_SESSION": "1"}),
            (self.neutral, {"CLAUDE_CODE_CHILD_SESSION": "0"}),
            (self.neutral, {"CLAUDE_CODE_CHILD_SESSION": ""}),
            (self.neutral, {"CLAUDE_CODE_CHILD_SESSION": "true"}),
            (opencode, {"OPENCODE_CONFIG_DIR": str(opencode.parent)}),
        ):
            with self.subTest(extra=extra):
                path = self.envoy("config-path", **base, **extra)
                self.assertEqual(path.returncode, 0, path.stderr)
                self.assertEqual(path.stdout.strip(), str(expected))

    def test_a_relative_path_the_rule_uses_is_refused_naming_it(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True}})
        for name, extra in (
            ("XDG_CONFIG_HOME", {"XDG_CONFIG_HOME": "rel"}),
            ("ENVOY_CONFIG_FILE", {"ENVOY_CONFIG_FILE": "envoy.json"}),
            ("CLAUDE_CONFIG_DIR", {"CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CONFIG_DIR": "claude"}),
            ("PI_CODING_AGENT_DIR", {"OMP_PROFILE": "work", "PI_CODING_AGENT_DIR": "agent"}),
            ("OPENCODE_CONFIG_DIR", {"OPENCODE_CONFIG_DIR": "opencode"}),
        ):
            with self.subTest(name):
                value = extra[name]
                for args in (("ps",), ("config-path",)):
                    result = self.envoy(*args, ENVOY_URL="http://x.test", **extra)
                    self.assert_refused(result, f"{name} is {value}, which is not an absolute path")
                    self.assertEqual(result.stdout, "")

    def test_a_relative_variable_the_rule_does_not_reach_is_not_refused(self) -> None:
        handed = self.write(self.root / "handed.json", {"envoy": {"enabled": True, "url": "http://handed.test"}})
        result = self.ps(ENVOY_CONFIG_FILE=str(handed), CLAUDE_CONFIG_DIR="claude", XDG_CONFIG_HOME="rel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://handed.test/v1/sessions"])
        self.curl_log.unlink()
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://neutral.test"}})
        result = self.ps(CLAUDE_CONFIG_DIR="claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://neutral.test/v1/sessions"])

    def test_a_checkout_envoy_json_is_never_read(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://neutral.test"}})
        checkout = self.root / "repo"
        self.write(checkout / ".envoy" / "envoy.json", {"envoy": {"enabled": True, "url": "http://repo.test", "token": "repo"}})
        result = self.envoy("ps", "--json", cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://neutral.test/v1/sessions"])
        self.assertEqual(self.bearers(), [])


class Listener(EnvoyCase):
    def test_an_enabled_section_names_the_listener_or_takes_the_default(self) -> None:
        for section, url in (
            ({"enabled": True, "url": "http://listener.test:9021/"}, "http://listener.test:9021/v1/sessions"),
            ({"enabled": True}, "http://127.0.0.1:9020/v1/sessions"),
        ):
            with self.subTest(section=section):
                self.write(self.neutral, {"envoy": section})
                self.curl_log.unlink(missing_ok=True)
                result = self.ps()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.called_urls(), [url])

    def test_send_posts_to_the_file_listener(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test"}})
        result = self.envoy("send", "notifications.role.example", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://listener.test/v1/messages/publish"])

    def test_enabled_false_wins_over_ENVOY_URL(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": False, "url": "http://listener.test"}})
        for extra in ({}, {"ENVOY_URL": "http://other.test"}):
            with self.subTest(extra=extra):
                result = self.ps(**extra)
                self.assert_refused(result, f"{self.neutral} sets envoy.enabled to false: Envoy is off")

    def test_without_an_enabled_section_only_a_variable_names_an_envoy(self) -> None:
        # A section without enabled: true counts for nothing, its url and token included.
        self.write(self.neutral, {"envoy": {"url": "http://listener.test", "token": "file-token"}})
        result = self.ps()
        self.assert_refused(
            result,
            f"{self.neutral} has no enabled envoy section, and neither ENVOY_URL nor ENVOY_NATS_URL is set: Envoy is off",
        )
        result = self.ps(ENVOY_URL="http://listener.test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://listener.test/v1/sessions"])
        self.assertEqual(self.bearers(), [])
        self.curl_log.unlink()
        result = self.ps(ENVOY_NATS_URL="nats://nats.test:4222")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://127.0.0.1:9020/v1/sessions"])

    def test_nats_url_needs_one_entry_after_javascript_trim(self) -> None:
        result = self.ps(ENVOY_NATS_URL=", \t\u00a0,\n\ufeff,")
        self.assert_refused(result, "neither ENVOY_URL nor ENVOY_NATS_URL is set")
        result = self.ps(ENVOY_NATS_URL=", \u00a0nats://nats.test:4222\ufeff,,")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://127.0.0.1:9020/v1/sessions"])

    def test_a_missing_file_needs_a_variable(self) -> None:
        result = self.ps()
        self.assert_refused(
            result, f"no envoy.json at {self.neutral}, and neither ENVOY_URL nor ENVOY_NATS_URL is set: Envoy is off"
        )
        result = self.ps(ENVOY_URL="http://listener.test", ENVOY_NATS_URL=" , ")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://listener.test/v1/sessions"])

    def test_a_file_that_is_not_a_valid_envoy_json_is_refused(self) -> None:
        secret = "SECRET-IN-A-BROKEN-FILE"
        cases = {
            "invalid JSON": '{"envoy": {"token": ' + secret + "}}",
            "two values": "{} {}",
            "envoy: expected an object": {"envoy": "x"},
            "unrecognized envoy key(s): envoy.tokn": {"envoy": {"enabled": True, "tokn": "x"}},
            "unrecognized dispatch key(s): dispatch.extra": {"dispatch": {"extra": 1}, "envoy": {"enabled": True}},
            "the top-level natsUrls is not read; move it to envoy.natsUrls": {"natsUrls": ["nats://x:4222"]},
            "envoy.url: must be an http or https URL": {"envoy": {"enabled": True, "url": "listener.test:9020"}},
            "envoy.enabled: expected a boolean": {"envoy": {"enabled": "true"}},
            "expected a JSON object": [],
        }
        for reason, content in cases.items():
            with self.subTest(reason):
                self.write(self.neutral, content)
                result = self.ps(ENVOY_URL="http://listener.test")
                self.assert_refused(result, f"{self.neutral}: ")
                self.assertIn("invalid JSON" if reason == "two values" else reason, result.stderr)
                self.assertNotIn(secret, result.stdout + result.stderr)

    def test_natsAuth_and_inbound_take_any_string(self) -> None:
        for key, value in (
            ("natsAuth", "broker"), ("natsAuth", "none"), ("natsAuth", "brokr"),
            ("inbound", "listener"), ("inbound", "nats"), ("inbound", ""),
        ):
            with self.subTest(key=key, value=value):
                self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", key: value}})
                self.curl_log.unlink(missing_ok=True)
                result = self.ps()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.called_urls(), ["http://listener.test/v1/sessions"])

    def test_natsAuth_and_inbound_refuse_another_type(self) -> None:
        for key, value in (("natsAuth", 1), ("natsAuth", True), ("natsAuth", None), ("inbound", 1)):
            with self.subTest(key=key, value=value):
                self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", key: value}})
                result = self.ps()
                self.assert_refused(result, f"{self.neutral}: ")
                self.assertEqual(result.stderr, f"envoy: {self.neutral}: envoy.{key}: expected a string\n")

    def test_a_blank_natsUrls_entry_is_refused(self) -> None:
        section = {"enabled": True, "url": "http://listener.test"}
        for urls in ([""], ["nats://a:4222", "  "], ["\t\n\u00a0\ufeff"]):
            with self.subTest(urls=urls):
                self.write(self.neutral, {"envoy": {**section, "natsUrls": urls}})
                self.assert_refused(
                    self.ps(), f"{self.neutral}: envoy.natsUrls: expected an array of strings, none of them empty"
                )
        for urls in (["nats://a:4222"], [], [" nats://a:4222 "]):
            with self.subTest(urls=urls):
                self.write(self.neutral, {"envoy": {**section, "natsUrls": urls}})
                self.curl_log.unlink(missing_ok=True)
                result = self.ps()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.called_urls(), ["http://listener.test/v1/sessions"])

    def test_ENVOY_URL_must_be_http(self) -> None:
        result = self.ps(ENVOY_URL="listener.test:9020")
        self.assert_refused(result, "ENVOY_URL must be an http or https URL")

    def test_http_kind_refuses_what_the_plugin_refuses(self) -> None:
        for url in ("http://127.0.0.1:65536", "http://127.0.0.256:9020", "http://[::1]x:9020"):
            for section, key in (("envoy", "url"), ("dispatch", "serverUrl")):
                with self.subTest(url=url, section=section):
                    config: dict[str, dict[str, object]] = {"envoy": {"enabled": True}, "dispatch": {}}
                    config[section][key] = url
                    _ = self.write(self.neutral, config)
                    self.assert_refused(self.ps(), f"{section}.{key}: must be an http or https URL")

    def test_http_kind_takes_what_the_plugin_takes(self) -> None:
        for url in ("http://127.1:9020", "http://[::1]:9020"):
            for section, key in (("envoy", "url"), ("dispatch", "serverUrl")):
                with self.subTest(url=url, section=section):
                    self.curl_log.unlink(missing_ok=True)
                    config: dict[str, dict[str, object]] = {"envoy": {"enabled": True}, "dispatch": {}}
                    config[section][key] = f"\u00a0{url}/\ufeff"
                    _ = self.write(self.neutral, config)
                    result = self.ps()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = url if section == "envoy" else "http://127.0.0.1:9020"
                    self.assertEqual(self.called_urls(), [f"{expected}/v1/sessions"])

    def test_ENVOY_URL_refuses_an_invalid_port(self) -> None:
        self.assert_refused(self.ps(ENVOY_URL="http://127.0.0.1:65536"), "ENVOY_URL must be an http or https URL")

    def path_without_bun(self) -> str:
        no_bun = self.root / "no-bun"
        no_bun.mkdir()
        for name in ("bash", "cat", "jq", "readlink"):
            command = shutil.which(name)
            assert command is not None, f"{name} is required"
            (no_bun / name).symlink_to(command)
        (no_bun / "curl").symlink_to(self.root / "bin" / "curl")
        return str(no_bun)

    def test_bun_missing_refuses_a_file_url(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test"}})
        self.assert_refused(
            self.ps(PATH=self.path_without_bun()),
            "http-url: bun is not on PATH; http-url reads URLs only with Bun's own new URL, as the Envoy session plugin does",
        )

    def test_bun_is_not_needed_without_urls(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": True}})
        result = self.ps(PATH=self.path_without_bun())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["http://127.0.0.1:9020/v1/sessions"])


class ConfigCheck(EnvoyCase):
    def test_config_check_checks_only_the_file_schema(self) -> None:
        marker = self.root / "token-command-ran"
        for config in (None, {"envoy": {"enabled": False, "url": "http://127.1:9020", "token": f"!touch {marker}"}}):
            with self.subTest(config=config):
                if config is not None:
                    _ = self.write(self.neutral, config)
                result = self.envoy("config-check", str(self.neutral), ENVOY_URL="not-a-url")
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                self.assertFalse(self.curl_log.exists())
                self.assertFalse(marker.exists())

    def test_config_check_refuses_an_invalid_url(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"url": "http://127.0.0.256:9020"}})
        result = self.envoy("config-check", str(self.neutral))
        self.assert_refused(result, f"{self.neutral}: envoy.url: must be an http or https URL")
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, f"envoy: {self.neutral}: envoy.url: must be an http or https URL\n")

    def test_config_check_refuses_an_unrecognized_key_first(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"extra": 1, "url": "http://127.0.0.256:9020"}})
        result = self.envoy("config-check", str(self.neutral))
        self.assert_refused(result, f"{self.neutral}: unrecognized envoy key(s): envoy.extra")
        self.assertEqual(result.stdout, "")


class SeedCheck(EnvoyCase):
    def test_classifies_only_the_seed_in_the_selected_file(self) -> None:
        file = self.root / "selected" / "envoy.json"
        _ = self.write(file.parent / "seed", "\u00a0seed-command\ufeff\n")
        for fields, word in (
            ({}, "none"),
            ({"natsSeed": ""}, "empty"),
            ({"natsSeed": "seed-literal"}, "literal"),
            ({"natsSeed": "!cat seed; echo seed-stderr >&2"}, "command"),
        ):
            with self.subTest(fields=fields):
                _ = self.write(file, {"envoy": {"enabled": False, "token": "!false", **fields}})
                result = self.envoy(
                    "seed-check", str(file.relative_to(self.root)),
                    NATS_NKEY_SEED="ignored seed", NATS_NKEY_SEED_FILE="ignored-pointer",
                )
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f"{word}\n", ""))
                self.assertFalse(self.curl_log.exists())

    def test_refuses_seed_values_without_printing_them(self) -> None:
        file = self.root / "selected.json"
        for seed, reason, hidden in (
            ("!echo seed-stdout; echo seed-stderr >&2; exit 1", "envoy.natsSeed's command exited with status 1", "seed-"),
            ("!printf 'a b'", "envoy.natsSeed's command printed more than one line, or whitespace inside its value", "a b"),
            ("seed\u00a0literal", "envoy.natsSeed holds whitespace or a control character", "seed\u00a0literal"),
            ("seed\0literal", "envoy.natsSeed holds whitespace or a control character", "seed"),
        ):
            with self.subTest(reason=reason):
                _ = self.write(file, {"envoy": {"natsSeed": seed}})
                result = self.envoy("seed-check", file.name)
                self.assert_refused(result, f"envoy: {file.name}: {reason}")
                self.assertEqual(result.stdout, "")
                self.assertNotIn(hidden, result.stdout + result.stderr)

    def test_checks_the_schema_before_running_the_seed_command(self) -> None:
        file = self.write(
            self.root / "selected.json",
            {"envoy": {"natsSeed": "!touch ran; echo seed-command"}, "dispatch": {"enabled": 1}},
        )
        result = self.envoy("seed-check", file.name)
        self.assert_refused(result, f"envoy: {file.name}: dispatch.enabled: expected a boolean")
        self.assertEqual(result.stdout, "")
        self.assertFalse((file.parent / "ran").exists())


class BearerCheck(EnvoyCase):
    def test_reports_none_for_the_selected_file_without_a_token(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": False}})
        file = self.write(self.root / "selected.json", {"envoy": {"enabled": True}})
        result = self.envoy("bearer-check", file.name)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "none\n", ""))
        self.assertFalse(self.curl_log.exists())

    def test_reports_bearer_without_printing_it_or_sending(self) -> None:
        file = self.root / "selected.json"
        pointer = self.write(self.root / "token", "  secret-pointer \n")
        for source, fields, extra in (
            ("literal", {"token": "secret-literal"}, {}),
            ("command", {"token": "!echo secret-command; echo secret-stderr >&2"}, {}),
            ("variable", {}, {"ENVOY_TOKEN": "secret-variable"}),
            ("pointer", {}, {"ENVOY_TOKEN_FILE": str(pointer)}),
        ):
            with self.subTest(source=source):
                _ = self.write(file, {"envoy": {"enabled": True, **fields}})
                result = self.envoy("bearer-check", file.name, **extra)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "bearer\n", ""))
                self.assertFalse(self.curl_log.exists())

    def test_refuses_unusable_bearers_without_printing_them_or_sending(self) -> None:
        file = self.root / "selected.json"
        missing = self.root / "secret-path-marker"
        other_origin = {"ENVOY_URL": "http://other.test"}
        wrong_origin = (
            f"ENVOY_URL names http://other.test, but {file.name}'s envoy.token is for http://listener.test; "
            "set ENVOY_TOKEN or ENVOY_TOKEN_FILE for it"
        )
        for token, extra, reason in (
            (
                "secret-literal",
                {"ENVOY_TOKEN_FILE": str(missing)},
                "ENVOY_TOKEN_FILE names a file that could not be read",
            ),
            (
                "secret-literal",
                {"ENVOY_TOKEN": "secret-with space"},
                "ENVOY_TOKEN holds whitespace or a control character",
            ),
            ("secret-literal", other_origin, wrong_origin),
            ("", {}, f"envoy.token in {file.name} must be a non-empty bearer token"),
            ("", other_origin, wrong_origin),  # The origin is checked before the token.
            ("!false", {}, f"{file.name}: envoy.token's command exited with status 1"),
            ("!true", {}, f"{file.name}: envoy.token's command printed nothing"),
        ):
            with self.subTest(token=token, reason=reason):
                _ = self.write(file, {"envoy": {"enabled": True, "url": "http://listener.test", "token": token}})
                result = self.envoy("bearer-check", file.name, **extra)
                self.assert_refused(result, f"envoy: {reason}")
                self.assertEqual(result.stdout, "")
                self.assertNotIn("secret-", result.stdout + result.stderr)


class Bearer(EnvoyCase):
    def test_the_file_token_is_sent_as_a_header_and_never_in_an_argv(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", "token": "file-token-1"}})
        result = self.envoy("send", "notifications.role.example", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.bearers(), ["file-token-1"])
        self.assertNotIn("file-token-1", self.curl_log.read_text(encoding="utf-8"))

    def test_ps_refuses_an_empty_file_token_without_sending(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": True, "token": ""}})
        result = self.ps()
        self.assert_refused(result, f"envoy.token in {self.neutral} must be a non-empty bearer token")
        self.assertEqual(result.stdout, "")

    def test_the_file_token_goes_only_to_its_own_listener(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", "token": "file-token-1"}})
        result = self.ps(ENVOY_URL="https://listener.test")
        self.assert_refused(
            result,
            f"ENVOY_URL names https://listener.test, but {self.neutral}'s envoy.token is for http://listener.test; "
            "set ENVOY_TOKEN or ENVOY_TOKEN_FILE for it",
        )
        # The same origin spelled another way: case, user info, the default port, a path.
        result = self.ps(ENVOY_URL="HTTP://user@Listener.TEST:80/base/")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called_urls(), ["HTTP://user@Listener.TEST:80/base/v1/sessions"])
        self.assertEqual(self.bearers(), ["file-token-1"])

    def test_a_file_token_without_a_url_pairs_with_the_default_listener(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "token": "file-token-1"}})
        result = self.ps(ENVOY_URL="http://127.0.0.1:9020")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.bearers(), ["file-token-1"])

    def test_the_variables_name_the_token_ahead_of_the_file(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", "token": "file-token-1"}})
        pointer = self.write(self.root / "token", "  pointed-token \n")
        for extra, bearer in (
            ({"ENVOY_TOKEN": "plain-token"}, "plain-token"),
            ({"ENVOY_TOKEN_FILE": str(pointer), "ENVOY_TOKEN": "plain-token"}, "pointed-token"),
            ({"ENVOY_TOKEN_FILE": "", "ENVOY_TOKEN": "plain-token"}, "plain-token"),
            # Another listener needs a token of its own, which a variable gives.
            ({"ENVOY_URL": "http://other.test", "ENVOY_TOKEN": "plain-token"}, "plain-token"),
        ):
            with self.subTest(extra=extra):
                self.headers.unlink(missing_ok=True)
                result = self.ps(**extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.bearers(), [bearer])

    def test_a_pointer_that_cannot_give_a_token_is_refused_never_bypassed(self) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "token": "file-token-1"}})
        empty = self.write(self.root / "empty", " \n")
        spaced = self.write(self.root / "spaced", "one two\n")
        missing = self.root / "secret-path-marker"
        nul = self.write(self.root / "nul", "\0")
        for path, reason in (
            (missing, "could not be read"),
            (empty, "is empty"),
            (spaced, "holds whitespace or a control character"),
            (nul, "holds whitespace or a control character"),
        ):
            with self.subTest(reason):
                result = self.ps(ENVOY_TOKEN_FILE=str(path))
                self.assert_refused(result, f"ENVOY_TOKEN_FILE names a file that {reason}")
                self.assertNotIn(str(path), result.stdout + result.stderr)
                self.assertNotIn("one two", result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")

    def test_pointer_contents_use_javascript_trim_and_sendability(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": True}})
        token = "pointer\u00a0secret"
        pointer = self.write(self.root / "token", token)
        result = self.ps(ENVOY_TOKEN_FILE=str(pointer))
        self.assert_refused(result, "ENVOY_TOKEN_FILE names a file that holds whitespace or a control character")
        self.assertNotIn(token, result.stdout + result.stderr)

        _ = self.write(pointer, "\u00a0\ufeffpointer-secret\ufeff\u00a0\n")
        result = self.ps(ENVOY_TOKEN_FILE=str(pointer), LC_ALL="C")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.bearers(), ["pointer-secret"])

    def test_a_token_a_header_line_cannot_carry_is_refused(self) -> None:
        for token in ("file token", "file\ufefftoken", "file\0token"):
            with self.subTest(token=token):
                _ = self.write(self.neutral, {"envoy": {"enabled": True, "token": token}})
                result = self.ps()
                self.assert_refused(result, f"{self.neutral}: envoy.token holds whitespace or a control character")
                self.assertNotIn(token, result.stdout + result.stderr)

    def test_the_environment_token_is_checked_without_trimming(self) -> None:
        _ = self.write(self.neutral, {"envoy": {"enabled": True}})
        for token in ("plain\ntoken", "a\u00a0b", "token\u00a0", "a\u0085b", "a\u009fb"):
            with self.subTest(token=token):
                result = self.ps(ENVOY_TOKEN=token)
                self.assert_refused(result, "ENVOY_TOKEN holds whitespace or a control character")
                self.assertNotIn(token, result.stdout + result.stderr)

    def test_the_environment_token_with_nbsp_is_refused_without_a_config_file(self) -> None:
        token = "a\u00a0b"
        result = self.ps(ENVOY_URL="http://listener.test", ENVOY_TOKEN=token)
        self.assert_refused(result, "ENVOY_TOKEN holds whitespace or a control character")
        self.assertNotIn(token, result.stdout + result.stderr)


class TokenCommand(EnvoyCase):
    def section(self, token: str, **more: object) -> None:
        self.write(self.neutral, {"envoy": {"enabled": True, "url": "http://listener.test", "token": token, **more}})

    def test_the_command_output_trimmed_is_the_token(self) -> None:
        self.section("!test \"$LC_ALL\" = C && printf '\u00a0\ufeffcommand-token-1\ufeff\u00a0\\n'")
        result = self.ps(LC_ALL="C")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.bearers(), ["command-token-1"])
        self.assertNotIn("command-token-1", result.stdout + result.stderr)

    def test_commands_run_beside_the_file_not_in_the_callers_directory(self) -> None:
        self.section("!cat tok")
        _ = self.write(self.neutral.parent / "tok", "beside-file-token")
        relative = str(self.neutral.relative_to(self.root))
        result = self.envoy("bearer-check", relative)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "bearer\n", ""))
        self.assertFalse(self.curl_log.exists())
        result = self.ps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.bearers(), ["beside-file-token"])

    def test_commands_cannot_read_a_token_only_in_the_callers_directory(self) -> None:
        self.section("!cat tok")
        _ = self.write(self.root / "tok", "caller-token")
        result = self.ps()
        self.assert_refused(result, f"{self.neutral}: envoy.token's command exited with status 1")
        self.assertNotIn("caller-token", result.stdout + result.stderr)

    def test_command_with_nonbreaking_space_inside_its_output_is_refused(self) -> None:
        token = "a\u00a0b"
        self.section(f"!printf '%s' '{token}'")
        result = self.ps()
        self.assert_refused(
            result, f"{self.neutral}: envoy.token's command printed more than one line, or whitespace inside its value",
        )
        self.assertNotIn(token, result.stdout + result.stderr)

    def test_a_broadcast_runs_the_command_once_for_every_call(self) -> None:
        runs = self.root / "runs"
        self.section(f"!echo run >>{runs}; echo command-token-1")
        sessions = [
            {"session_id": f"0000000{n}-0000-0000-0000-000000000000", "machine_id": HOST, "dir": "/x", "title": f"s{n}"}
            for n in (1, 2)
        ]
        self.sessions.write_text(json.dumps(sessions), encoding="utf-8")
        result = self.envoy("broadcast", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 sent, 0 failed", result.stdout)
        self.assertEqual(runs.read_text(encoding="utf-8").splitlines(), ["run"])
        self.assertEqual(self.bearers(), ["command-token-1"] * 3)

    def test_a_failing_command_is_refused_naming_the_field_and_file_never_its_output(self) -> None:
        self.section("!echo SECRET-OUT; echo SECRET-ERR >&2; exit 3")
        result = self.ps()
        self.assert_refused(result, f"{self.neutral}: envoy.token's command exited with status 3")
        self.assertNotIn("SECRET", result.stdout + result.stderr)

    def test_output_no_header_can_carry_is_refused(self) -> None:
        for command, reason in (
            ("!printf 'SECRET-ONE\\nSECRET-TWO\\n'", "printed more than one line, or whitespace inside its value"),
            ("!true", "printed nothing"),
        ):
            with self.subTest(reason):
                self.section(command)
                result = self.ps()
                self.assert_refused(result, f"{self.neutral}: envoy.token's command {reason}")
                self.assertNotIn("SECRET", result.stdout + result.stderr)

    def test_a_background_process_holding_stdout_does_not_hold_envoy(self) -> None:
        self.section("!sleep 8 & echo command-token-1")
        started = time.monotonic()
        result = self.ps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.bearers(), ["command-token-1"])

    def test_a_command_past_the_limit_is_refused_and_killed_with_its_children(self) -> None:
        survivor = self.root / "survivor"
        self.section(f"!(sleep 12; touch {survivor}) & sleep 30")
        started = time.monotonic()
        result = self.ps()
        self.assert_refused(result, f"{self.neutral}: envoy.token's command did not finish within 10 s")
        self.assertLess(time.monotonic() - started, 20)
        time.sleep(max(0.0, 13 - (time.monotonic() - started)))
        self.assertFalse(survivor.exists(), "the command's background child outlived the limit")

    def test_the_command_runs_only_when_its_token_is_used(self) -> None:
        marker = self.root / "ran"
        for name, extra, section in (
            ("a variable names the token", {"ENVOY_TOKEN": "plain-token"}, {"enabled": True}),
            ("the section is not enabled", {"ENVOY_URL": "http://listener.test"}, {}),
            ("another listener", {"ENVOY_URL": "http://other.test"}, {"enabled": True}),
        ):
            with self.subTest(name):
                self.write(self.neutral, {"envoy": {**section, "token": f"!touch {marker}; echo t"}})
                self.ps(**extra)
                self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
