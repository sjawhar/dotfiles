#!/usr/bin/env python3
"""A credential helper keeps the invocation name that selects its provider."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

import test_agentbox_dirs as directory_tests


# A helper payload that answers only under the name that selects it, as a multi-call binary does.
PAYLOAD = (
    '[ "${0##*/}" = docker-credential-named ] || exit 41\n'
    '[ "$1" = get ] || exit 42\n'
    'IFS= read -r registry || [ -n "$registry" ]\n'
    'printf \'{"Username":"fixture","Secret":"fixture-secret","ServerURL":"%s"}\\n\' "$registry"'
)


class HelperInvocation(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = directory_tests.AgentboxDirs(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        directory_tests.write_stub(self.fixture.root / "bin", "jq", 'exec /usr/bin/jq "$@"')
        (self.fixture.home / ".docker/config.json").write_text('{"credsStore":"named"}')

    def assert_bound(self, directory: Path, target: Path) -> None:
        """With DIRECTORY first on the launcher's PATH, TARGET is bound into the box under the
        helper's name, the box's wrapper runs it there, and it answers under that name."""
        self.fixture.env["PATH"] = f"{directory}:{self.fixture.env['PATH']}"
        args = self.fixture.run_args_of("--dir", str(self.fixture.lane))
        binds = self.fixture.binds_of(args)
        helper_bind = next(bind for bind in binds if bind.endswith(":/opt/agentbox/docker-helpers"))
        aliases = Path(helper_bind.split(":")[0])
        boxed = "/opt/agentbox/docker-helper-bin/0/docker-credential-named"
        self.assertIn(f"{target}:{boxed}", binds,
                      "the helper payload is bound under its selecting name inside the box")
        self.assertIn(boxed, (aliases / "docker-credential-named").read_text())
        # Outside a box, run the bound payload under the same basename the box gives it.
        stand_in = self.fixture.root / "boxed-helper"
        stand_in.mkdir()
        (stand_in / "docker-credential-named").symlink_to(target)
        result = subprocess.run([str(stand_in / "docker-credential-named"), "get"], input="registry.example",
                                capture_output=True, text=True, timeout=30,
                                env={**os.environ, "PATH": "/usr/bin:/bin"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["ServerURL"], "registry.example")

    def test_external_name_selecting_symlink_keeps_its_name(self) -> None:
        directory = self.fixture.root / "external-bin"
        directory_tests.write_stub(directory, "mise", PAYLOAD)
        (directory / "docker-credential-named").symlink_to(directory / "mise")
        self.assert_bound(directory, directory / "mise")

    def test_a_host_mise_shim_gives_the_box_the_binary_mise_names(self) -> None:
        """A shim in the host's mise shims dir runs its tool from the host's mise store, which no
        box mounts: the box gets the installed binary `mise which` names, not mise."""
        payload_dir = self.fixture.home / ".mise/installs/named/1/bin"
        directory_tests.write_stub(payload_dir, "docker-credential-named", PAYLOAD)
        payload = payload_dir / "docker-credential-named"
        mise = self.fixture.home / ".mise/bin/mise"
        directory_tests.write_stub(mise.parent, "mise",
                                   f'[ "$*" = "which -C / docker-credential-named" ] || exit 43\necho {payload}')
        shims = self.fixture.home / ".mise/shims"
        shims.mkdir(parents=True)
        (shims / "docker-credential-named").symlink_to(mise)
        self.assert_bound(shims, payload)


if __name__ == "__main__":
    unittest.main()
