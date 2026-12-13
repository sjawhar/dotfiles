#!/usr/bin/env python3
"""laptop/aws-signin: each AWS sign-in page opens in the browser that holds the account's login.

Each case runs `aws-signin aws <args>` as .bashrc's aws function does, with stubs first on PATH:
an aws that records the environment it got and then opens a fixed URL with "$BROWSER" as AWS CLI
does (and answers `configure get sso_session` from a fixed table), and brave-browser, flatpak,
xdg-open and the caller's own BROWSER, which record their arguments. HOME holds a flatpak Chrome
Local State.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "laptop" / "aws-signin"
URL = "https://oidc.us-west-2.amazonaws.com/authorize?response_type=code&state=test"
PROFILES = {"Profile 4": {"name": "Theorem"}, "Profile 5": {"name": "Trajectory Admin"}, "Profile 7": {"name": "trajectorylabs.net"}}

AWS_STUB = """#!/bin/bash
if [ "$1 $2 $3 $4" = "configure get sso_session --profile" ]; then
    case $5 in management | default) echo trajectorylabs ;; *) exit 1 ;; esac
    exit 0
fi
printf 'BROWSER=%s PROFILE=%s SESSION=%s ARGS=%s\\n' "${BROWSER-unset}" "${AWS_SIGNIN_PROFILE-unset}" \\
    "${AWS_SIGNIN_SSO_SESSION-unset}" "$*" > "$T/aws"
exec "$BROWSER" "$URL"
"""
RECORDER = """#!/bin/bash
printf '%s BROWSER=%s\\n' "$*" "${BROWSER-unset}" > "$T/$(basename "$0").tmp"
mv "$T/$(basename "$0").tmp" "$T/$(basename "$0")"
"""


@dataclass
class World:
    root: Path

    @property
    def fakes(self) -> Path:
        return self.root / "fakes"

    @property
    def local_state(self) -> Path:
        return self.root / "home/.var/app/com.google.Chrome/config/google-chrome/Local State"

    def run(self, *args: str, display: bool = True, **env: str) -> subprocess.CompletedProcess[str]:
        base = {
            "HOME": str(self.root / "home"),
            "PATH": f"{self.fakes}:/usr/bin:/bin",
            "T": str(self.root),
            "URL": URL,
            "BROWSER": str(self.fakes / "default-opener"),
        }
        if display:
            base["WAYLAND_DISPLAY"] = "wayland-test"
        result = subprocess.run(
            [str(SCRIPT), "aws", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**base, **env},
        )
        assert result.returncode == 0, result.stderr
        return result

    def opened(self, opener: str) -> str:
        record = self.root / opener
        deadline = time.monotonic() + 10
        while not record.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return record.read_text(encoding="utf-8")


def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.fakes.mkdir()
    for name, body in {"aws": AWS_STUB, "brave-browser": RECORDER, "flatpak": RECORDER, "xdg-open": RECORDER, "default-opener": RECORDER}.items():
        _ = (w.fakes / name).write_text(body, encoding="utf-8")
        (w.fakes / name).chmod(0o755)
    w.local_state.parent.mkdir(parents=True)
    _ = w.local_state.write_text(json.dumps({"profile": {"info_cache": PROFILES}}), encoding="utf-8")
    return w


def test_personal_opens_in_brave(tmp_path: Path) -> None:
    w = world(tmp_path)

    _ = w.run("login", "--profile", "personal")

    assert w.opened("brave-browser").startswith(f"{URL} ")
    assert not (tmp_path / "flatpak").exists()


def test_a_trajectorylabs_profile_opens_in_the_chrome_profile_of_that_name(tmp_path: Path) -> None:
    w = world(tmp_path)

    _ = w.run("sso", "login", "--profile", "management")

    assert w.opened("flatpak").startswith(f"run com.google.Chrome --profile-directory=Profile 7 {URL} ")


def test_the_sso_session_flag_wins_over_aws_profile(tmp_path: Path) -> None:
    w = world(tmp_path)

    _ = w.run("sso", "login", "--sso-session=trajectorylabs", AWS_PROFILE="personal")

    assert "--profile-directory=Profile 7" in w.opened("flatpak")
    assert not (tmp_path / "brave-browser").exists()


def test_another_profile_opens_in_the_default_browser_without_the_router_in_browser(tmp_path: Path) -> None:
    w = world(tmp_path)

    _ = w.run("sso", "login", "--profile", "other")

    assert w.opened("xdg-open") == f"{URL} BROWSER=unset\n"


def test_a_missing_chrome_profile_says_so_and_opens_the_default_browser(tmp_path: Path) -> None:
    w = world(tmp_path)
    _ = w.local_state.write_text(json.dumps({"profile": {"info_cache": {"Profile 4": {"name": "Theorem"}}}}))

    result = w.run("sso", "login", "--profile", "management")

    assert w.opened("xdg-open") == f"{URL} BROWSER=unset\n"
    assert "names no Chrome profile trajectorylabs.net" in result.stderr


def test_without_a_display_aws_runs_unchanged(tmp_path: Path) -> None:
    w = world(tmp_path)

    _ = w.run("login", "--profile", "personal", display=False)

    assert (tmp_path / "aws").read_text(encoding="utf-8") == (
        f"BROWSER={w.fakes / 'default-opener'} PROFILE=unset SESSION=unset ARGS=login --profile personal\n"
    )
    assert w.opened("default-opener").startswith(f"{URL} ")
