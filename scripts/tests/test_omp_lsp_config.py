#!/usr/bin/env python3
"""omp/lsp.json: omp lays the gopls entry over its own default gopls entry and starts the server as `command`
followed by `args`. Started that way, the entry runs `gopls serve` with GOMEMLIMIT=3GiB in its environment, and it
leaves to omp's default the keys that decide whether omp starts gopls at all."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import NotRequired, TypedDict, cast

DOTFILES = Path(__file__).resolve().parents[2]
LSP_CONFIG = DOTFILES / "omp" / "lsp.json"
STUB = """#!/usr/bin/env python3
import json, os, sys
with open(sys.argv[0] + ".json", "w") as record:
    json.dump({"argv": sys.argv[1:], "gomemlimit": os.environ.get("GOMEMLIMIT")}, record)
"""
# omp's default gopls entry sets these to Go's file types and project markers. Set here, one replaces that default: a
# list without Go's stops omp from starting gopls for Go projects, and an empty one makes omp ignore this whole entry.
START_KEYS = ("fileTypes", "rootMarkers")


class Server(TypedDict):
    command: str
    args: NotRequired[list[str]]
    disabled: NotRequired[bool]
    fileTypes: NotRequired[list[str]]
    rootMarkers: NotRequired[list[str]]


class Started(TypedDict):
    argv: list[str]
    gomemlimit: str | None


class GoplsServerTest(unittest.TestCase):
    def gopls_entry(self) -> Server:
        config = cast(dict[str, dict[str, Server]], json.loads(LSP_CONFIG.read_text(encoding="utf-8")))
        servers = config["servers"]
        self.assertIn("gopls", servers, "omp/lsp.json starts gopls with omp's default command")
        return servers["gopls"]

    def test_omp_starts_gopls_for_go_projects(self) -> None:
        gopls = self.gopls_entry()
        self.assertFalse(gopls.get("disabled", False), "omp starts no server whose entry is disabled")
        for key in START_KEYS:
            self.assertNotIn(key, gopls, f"{key} replaces omp's default, which starts gopls for Go projects")

    def test_gopls_starts_serving_with_a_memory_limit(self) -> None:
        gopls = self.gopls_entry()
        with tempfile.TemporaryDirectory() as scratch:
            stub = Path(scratch) / "gopls"
            _ = stub.write_text(STUB, encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            env = {key: value for key, value in os.environ.items() if key != "GOMEMLIMIT"}
            env["PATH"] = f"{scratch}{os.pathsep}{env.get('PATH', '')}"
            _ = subprocess.run([gopls["command"], *gopls.get("args", [])], env=env, check=True, timeout=30)
            started = cast(Started, json.loads(Path(f"{stub}.json").read_text(encoding="utf-8")))
        self.assertEqual(started["argv"], ["serve"])
        self.assertEqual(started["gomemlimit"], "3GiB")


if __name__ == "__main__":
    _ = unittest.main()
