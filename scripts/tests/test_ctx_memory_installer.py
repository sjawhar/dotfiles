#!/usr/bin/env python3
"""installers/ctx-memory.sh links omp's memory-graph rule while the memory graph answers.

The graph's address (CTX_SERVER, the caller's first) and the rule come from the private overlay
(.secrets/dotfiles, scripts/overlay-env.sh). Without them the installer links nothing, says so in one
line, and install.sh, which sources it under `set -euo pipefail`, carries on. A link to the rule's old
place in the checkout's omp/rules/ moves to the overlay's rule, or goes when the overlay has none.
curl is a stub that answers only http://ctx.example.com and logs each call.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
HEALTHY = "http://ctx.example.com"
OVERLAY_NOTICE = "comes from the private overlay at"


class CtxMemoryInstaller(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.dotfiles = root / "dotfiles"
        self.dotfiles.mkdir()
        for name in ("installers", "scripts"):
            (self.dotfiles / name).symlink_to(DOTFILES / name)
        self.rule = self.home / ".omp" / "agent" / "rules" / "memory-graph.md"
        self.old_rule = self.dotfiles / "omp" / "rules" / "memory-graph.md"
        self.private = self.dotfiles / ".secrets" / "dotfiles"
        self.curl_log = root / "curl.log"
        stubs = root / "bin"
        stubs.mkdir()
        curl = stubs / "curl"
        _ = curl.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >>"{self.curl_log}"\n'
                            f'for url; do :; done\n[[ "$url" == "{HEALTHY}/healthz" ]]\n', encoding="utf-8")
        curl.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{stubs}:/usr/bin:/bin", "DOTFILES_DIR": str(self.dotfiles)}

    def overlay(self, server: str | None, rule: bool) -> Path:
        """The overlay: env.sh naming SERVER as CTX_SERVER (no such name when None), and the rule when RULE."""
        (self.private / "omp" / "rules").mkdir(parents=True, exist_ok=True)
        _ = (self.private / "env.sh").write_text(f"CTX_SERVER={server}\n" if server else "OTHER=1\n", encoding="utf-8")
        source = self.private / "omp" / "rules" / "memory-graph.md"
        if rule:
            _ = source.write_text("# memory graph\n", encoding="utf-8")
        else:
            source.unlink(missing_ok=True)
        return source

    def install(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """Source the installer as install.sh does, then print a marker install.sh's next step would."""
        script = ('set -euo pipefail\nsource "$DOTFILES_DIR/installers/ctx-memory.sh"\necho "next step ran"\n')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**self.env, **extra},
                                check=False, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (0, "next step ran\n"), result.stderr)
        return result

    def test_the_overlays_rule_is_linked_while_the_graph_answers(self) -> None:
        source = self.overlay(HEALTHY, rule=True)
        for run in ("first", "second"):
            with self.subTest(run=run):
                result = self.install()
                self.assertEqual(os.readlink(self.rule), str(source))
                self.assertNotIn(OVERLAY_NOTICE, result.stderr)
        self.assertEqual(self.curl_log.read_text(encoding="utf-8").count(f"{HEALTHY}/healthz"), 2)

    def test_the_callers_address_wins_over_the_overlays(self) -> None:
        source = self.overlay("http://down.example.com", rule=True)
        _ = self.install(CTX_SERVER=HEALTHY)
        self.assertEqual(os.readlink(self.rule), str(source))
        self.assertNotIn("down.example.com", self.curl_log.read_text(encoding="utf-8"))

    def test_without_the_overlay_nothing_is_linked_or_asked(self) -> None:
        """No overlay, or one without the address or without the rule: no link, no probe of any address,
        and one line naming what is missing."""
        for server, rule, missing in ((None, False, ("CTX_SERVER", "omp/rules/memory-graph.md")),
                                      (None, True, ("CTX_SERVER",)), (HEALTHY, False, ("omp/rules/memory-graph.md",))):
            with self.subTest(server=server, rule=rule):
                if server or rule:
                    _ = self.overlay(server, rule)
                result = self.install()
                self.assertFalse(os.path.lexists(self.rule))
                self.assertFalse(self.curl_log.exists(), "the installer probed an address the overlay did not give")
                notices = [line for line in result.stderr.splitlines() if OVERLAY_NOTICE in line]
                self.assertEqual(len(notices), 1, result.stderr)
                for name in missing:
                    self.assertIn(name, notices[0])

    def test_a_link_to_the_rules_old_place_moves_to_the_overlay_or_goes(self) -> None:
        """The graph is down here, so only the old-link step acts. A link elsewhere stays."""
        self.rule.parent.mkdir(parents=True)
        self.rule.symlink_to(self.old_rule)
        source = self.overlay("http://down.example.com", rule=True)
        result = self.install()
        self.assertEqual(os.readlink(self.rule), str(source))
        self.assertIn("did not answer; leaving the installed rule in place", result.stderr)
        self.rule.unlink()
        self.rule.symlink_to(self.old_rule)
        source.unlink()
        _ = self.install()
        self.assertFalse(os.path.lexists(self.rule))
        # The record scripts/omp-link-rules reads, so its next run links the overlay's copy once it exists.
        wanted = self.home / ".local" / "state" / "dotfiles" / "memory-graph-wanted"
        self.assertIn(f"pointed at {self.old_rule}", wanted.read_text(encoding="utf-8"))
        wanted.unlink()
        own = self.home / "own-rule.md"
        self.rule.symlink_to(own)
        _ = self.install()
        self.assertEqual(os.readlink(self.rule), str(own))


if __name__ == "__main__":
    unittest.main()
