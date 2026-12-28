#!/usr/bin/env python3
"""mise installs the tmux and protoc pins from their release download URLs and makes no other request.

mise's github: and aqua: backends look a release up before they download it, also for an exact pin. mise
2026.8.12, the pod image's, asks api.github.com for the repository's releases; mise 2026.10.11, which
installers/mise.sh pins, asks mise-versions.jdx.dev, a copy of that API run by mise's author, when it has no
GitHub token, and api.github.com when it has one; the github: backend then checks the release's build
attestation the same way. Where [settings.github] credential_command gives mise no token, as in an agent
session without one, the api.github.com calls count against GitHub's anonymous limit of 60 calls an hour for
each address: on 27 Dec 2026 GitHub refused six such calls for these two pins in four minutes. With a token
they spend the token's own budget on every install. A mise.lock does not help: mise then takes the URL from the
lockfile, but still checks the attestation, and without a token that fails. So mise.toml pins both through the
http: backend, with each platform's release download URL and its sha256: mise downloads the archive, checks it
against the sha256, and asks nothing else.

ReleaseDownloadsOnly installs the two pins as mise.toml writes them, with its [settings], in a mise of its own:
HOME and mise's data, cache and state directories in a temporary directory, no other configuration, and no
GitHub token in the environment. MISE_LOG_HTTP=1 makes mise print a line for each HTTP request it makes, and
MISE_DISABLE_UPDATE_WARNING=1 stops its own check for a newer mise. The case fails on any request that is not a
download of a URL the pins name, and on a run whose log holds no download of a pin, since that log saw nothing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
MISE_TOML = ROOT / "mise.toml"
# Each command, with the arguments that make it print its version. Its pin is the [tools] entry whose name,
# after the backend and the repository owner, is the command or starts with it and a dash
# ("github:sjawhar/tmux-builds" and "http:tmux" for tmux).
COMMANDS = {"tmux": ["-V"], "protoc": ["--version"]}
# The platforms the dev boxes, the pod image and the laptops run.
PLATFORMS = ("linux-x64", "linux-arm64", "macos-x64", "macos-arm64")
REQUEST = re.compile(r"\b(GET|HEAD|POST|PUT|PATCH|DELETE) (https?://\S+)")
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def config() -> dict:
    with MISE_TOML.open("rb") as f:
        return tomllib.load(f)


def pin_of(command: str, tools: dict) -> tuple[str, object]:
    found = []
    for key, value in tools.items():
        name = key.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
        if name == command or name.startswith(f"{command}-"):
            found.append((key, value))
    if len(found) != 1:
        raise AssertionError(f"mise.toml's [tools] should hold one pin of {command}, not {[key for key, _ in found]}")
    return found[0]


def pinned_urls(value: object) -> set[str]:
    if not isinstance(value, dict):
        return set()
    return {asset["url"] for asset in value.get("platforms", {}).values() if "url" in asset}


def toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(key)} = {toml_value(item)}" for key, item in value.items()) + " }"
    raise TypeError(f"cannot write {type(value).__name__} as TOML")


class HttpPins(unittest.TestCase):
    """Each pin names a release download URL and a sha256 for every platform."""

    def test_every_platform_has_a_release_download_url_and_a_sha256(self) -> None:
        tools = config()["tools"]
        for command in COMMANDS:
            key, value = pin_of(command, tools)
            with self.subTest(pin=key):
                self.assertTrue(key.startswith("http:"), f"{key} is not an http: pin")
                assert isinstance(value, dict)
                platforms = value.get("platforms", {})
                self.assertEqual(sorted(platforms), sorted(PLATFORMS))
                for platform, asset in platforms.items():
                    url = urlparse(asset["url"])
                    self.assertEqual((url.scheme, url.netloc), ("https", "github.com"), asset["url"])
                    self.assertRegex(url.path, rf"^/[^/]+/[^/]+/releases/download/v?{re.escape(value['version'])}/", asset["url"])
                    self.assertRegex(asset["checksum"], r"^sha256:[0-9a-f]{64}$", platform)


class ReleaseDownloadsOnly(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        installed = ROOT / "bin" / "mise"
        mise = str(installed) if os.access(installed, os.X_OK) else shutil.which("mise")
        if mise is None:
            self.skipTest("no mise: neither bin/mise (installers/mise.sh) nor one on PATH")
        self.mise = mise
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "home").mkdir()
        whole = config()
        self.pins = dict(pin_of(command, whole["tools"]) for command in COMMANDS)
        text = "\n".join([
            "[settings]",
            *(f"{json.dumps(key)} = {toml_value(value)}" for key, value in whole.get("settings", {}).items()),
            "",
            "[tools]",
            *(f"{json.dumps(key)} = {toml_value(value)}" for key, value in self.pins.items()),
            "",
        ])
        self.assertEqual(tomllib.loads(text), {"settings": whole.get("settings", {}), "tools": self.pins})
        self.config = self.root / "config.toml"
        self.config.write_text(text, encoding="utf-8")
        self.log: list[str] = []

    def mise_run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root / "home"),
            "MISE_DATA_DIR": str(self.root / "data"),
            "MISE_CACHE_DIR": str(self.root / "cache"),
            "MISE_STATE_DIR": str(self.root / "state"),
            "MISE_GLOBAL_CONFIG_FILE": str(self.config),
            "MISE_SYSTEM_CONFIG_FILE": str(self.root / "no-system-config.toml"),
            "MISE_CEILING_PATHS": str(self.root),
            "MISE_LOG_HTTP": "1",
            "MISE_DISABLE_UPDATE_WARNING": "1",
            "MISE_YES": "1",
        }
        result = subprocess.run([self.mise, *args], cwd=self.root, env=env, capture_output=True, text=True,
                                timeout=600, check=False)
        self.log.append(ESCAPE.sub("", result.stdout + result.stderr))
        return result

    def test_the_pins_install_and_run_from_their_downloads_alone(self) -> None:
        install = self.mise_run("install", *self.pins)
        self.assertEqual(install.returncode, 0, install.stderr)
        for command, args in COMMANDS.items():
            which = self.mise_run("which", command)
            self.assertEqual(which.returncode, 0, which.stderr)
            ran = subprocess.run([which.stdout.strip(), *args], capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(ran.returncode, 0, ran.stderr)
        requests = [(method, url) for text in self.log for method, url in REQUEST.findall(text)]
        downloads = set().union(*(pinned_urls(value) for value in self.pins.values()))
        self.assertEqual([f"{method} {url}" for method, url in requests if method not in ("GET", "HEAD") or url not in downloads],
                         [], "mise made requests besides the pinned downloads")
        for key, value in self.pins.items():
            self.assertTrue(any(url in pinned_urls(value) for _, url in requests),
                            f"the HTTP log holds no download of {key}: {requests}")


if __name__ == "__main__":
    unittest.main()
