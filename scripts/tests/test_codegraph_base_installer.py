#!/usr/bin/env python3
"""installers/codegraph-base.sh copies a Legion worker release's CodeGraph to the host for shims/codegraph.

The release is one line, LEGION_WORKER_IMAGE: empty until a legion-worker image carries codegraph-base
(dispatch://INFRA-6812), then its digest. The installer copies that image's /opt/codegraph and the Node binary it runs
on to ${XDG_DATA_HOME:-~/.local/share}/codegraph-base/<digest>/codegraph, with node a file of its own in place of the
image's link to /opt/node/bin/node, checks the copy, and points current at it. shims/codegraph runs
current/codegraph/bin/codegraph. A second run changes nothing; a new pin adds a copy and moves current; an image
without codegraph-base, or an agent box, gets nothing.

Technique: each case runs a copy of the installer whose pin line is the case's, beside the real installers/lib.sh,
so no case depends on the pin the repository holds. docker is a stand-in that records its calls and serves a
stand-in image from a scratch directory. The image's codegraph-base stand-in answers classify with 10 (unlisted), as
the real one does for a directory outside any repository.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, override

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "codegraph-base.sh"
PIN = re.compile(r"^LEGION_WORKER_IMAGE=(.*)$", re.MULTILINE)
REPOSITORY = "ghcr.io/cybermonklabs/legion-worker"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64

DOCKER = r"""#!/bin/bash
printf '%s\n' "$*" >> "$DOCKER_LOG"
case "$1 ${2:-}" in
    "image inspect") [[ -e "$FAKE_IMAGES/${3##*@sha256:}.present" ]] ;;
    "pull --quiet") : ;;
    "create "*) [[ -d "$FAKE_IMAGES/${2##*@sha256:}" ]] || exit 1; echo "ctr-${2##*@sha256:}" ;;
    "cp ctr-"*) src="${2#ctr-}"; digest="${src%%:*}"; cp -a "$FAKE_IMAGES/$digest${src#*:}" "$3" ;;
    "rm -f") : ;;
    "image rm") : ;;
    *) echo "docker stand-in: unexpected $*" >&2; exit 64 ;;
esac
"""


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class CodegraphBaseInstaller(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    images: Path = Path()
    log: Path = Path()
    stubs: Path = Path()
    data: Path = Path()

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.images = self.root / "images"
        self.log = self.root / "docker.log"
        self.stubs = self.root / "stubs"
        executable(self.stubs / "docker", DOCKER)
        self.data = self.home / ".local" / "share" / "codegraph-base"

    def image(self, digest: str, *, with_base: bool = True, present: bool = False) -> None:
        """A stand-in legion-worker image: /opt/codegraph as worker.Dockerfile lays it out, and /opt/node."""
        opt = self.images / digest / "opt"
        cg = opt / "codegraph"
        executable(cg / "bin" / "codegraph", f'#!/bin/sh\necho "launcher {digest[:4]} $*"\n')
        executable(cg / "libexec" / "codegraph", '#!/bin/sh\necho "codegraph 1.6.4"\n')
        _ = (cg / "libexec" / "codegraph-build-lock.py").write_text("# lock\n", encoding="utf-8")
        (cg / "lib" / "dist").mkdir(parents=True)
        (cg / "node").symlink_to("/opt/node/bin/node")
        if with_base:
            executable(cg / "libexec" / "codegraph-base" / "codegraph-base",
                       '#!/bin/sh\n[ "$1" = classify ] && exit 10\nexit 2\n')
            executable(cg / "libexec" / "codegraph-base" / "intercept", "#!/bin/sh\nexit 2\n")
            (cg / "bin" / "codegraph-base").symlink_to("../libexec/codegraph-base/codegraph-base")
        executable(opt / "node" / "bin" / "node", "#!/bin/sh\necho v24.22.1\n")
        if present:
            (self.images / f"{digest}.present").touch()

    def installer(self, pin: str) -> Path:
        """A copy of the installer with PIN as its LEGION_WORKER_IMAGE line, beside the real lib.sh."""
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(len(PIN.findall(text)), 1, "the installer has not exactly one LEGION_WORKER_IMAGE= line")
        copy = self.root / "dotfiles" / "installers" / "codegraph-base.sh"
        copy.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copy(DOTFILES / "installers" / "lib.sh", copy.parent / "lib.sh")
        executable(copy, PIN.sub(lambda _: f"LEGION_WORKER_IMAGE={pin}", text))
        return copy

    def install(self, pin: str, **env: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "TMPDIR": str(self.root),
            "DOCKER_LOG": str(self.log),
            "FAKE_IMAGES": str(self.images),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "no-agentbox-identity"),
            **env,
        }
        return subprocess.run(["bash", str(self.installer(pin))], capture_output=True, text=True, env=environment,
                              cwd=self.root, check=False, timeout=60)

    def calls(self) -> list[str]:
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return [call.split()[0] + " " + call.split()[1] for call in calls]

    def test_the_repository_pin_is_one_line_empty_or_a_legion_worker_digest(self) -> None:
        pins = cast(list[str], PIN.findall(INSTALLER.read_text(encoding="utf-8")))
        self.assertEqual(len(pins), 1, pins)
        self.assertRegex(pins[0], rf"^(|{re.escape(REPOSITORY)}@sha256:[0-9a-f]{{64}})$")

    def test_no_pin_installs_nothing_and_says_so(self) -> None:
        result = self.install("")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no Legion worker release is pinned", result.stdout)
        self.assertEqual((self.calls(), self.data.exists()), ([], False))

    def test_a_pinned_release_is_copied_checked_and_made_current_and_a_second_run_changes_nothing(self) -> None:
        self.image(DIGEST_A)
        pin = f"{REPOSITORY}@sha256:{DIGEST_A}"
        result = self.install(pin)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), ["image inspect", "pull --quiet", f"create {pin}",
                                        f"cp ctr-{DIGEST_A}:/opt/codegraph", f"cp ctr-{DIGEST_A}:/opt/node/bin/node",
                                        "rm -f", "image rm"])
        copy = self.data / DIGEST_A / "codegraph"
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
        node = copy / "node"
        self.assertTrue(node.is_file() and not node.is_symlink() and os.access(node, os.X_OK), "node is not the binary")
        for relative in ("bin/codegraph", "libexec/codegraph", "libexec/codegraph-build-lock.py",
                         "libexec/codegraph-base/codegraph-base", "libexec/codegraph-base/intercept"):
            self.assertTrue((copy / relative).is_file(), relative)
        launcher = self.data / "current" / "codegraph" / "bin" / "codegraph"
        self.assertEqual(subprocess.run([launcher, "status"], capture_output=True, text=True, check=True).stdout,
                         "launcher aaaa status\n", "shims/codegraph's path does not run the release's launcher")
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

        again = self.install(pin)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.calls(), [], "a second run called docker")
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)

    def test_an_image_docker_already_holds_is_neither_pulled_nor_removed(self) -> None:
        self.image(DIGEST_A, present=True)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertNotIn("pull --quiet", calls)
        self.assertNotIn("image rm", calls)

    def test_an_image_without_codegraph_base_is_refused_and_leaves_nothing(self) -> None:
        self.image(DIGEST_A, with_base=False)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("codegraph-base", result.stderr)
        self.assertIn("rm -f", self.calls(), "the container was not removed")
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), [], "a copy, staging or current was left")

    def test_a_new_pin_adds_its_copy_moves_current_and_keeps_the_old_copy_for_a_rollback(self) -> None:
        self.image(DIGEST_A)
        self.image(DIGEST_B)
        self.assertEqual(self.install(f"{REPOSITORY}@sha256:{DIGEST_A}").returncode, 0)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_B}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_B)
        self.assertTrue((self.data / DIGEST_A / "codegraph" / "bin" / "codegraph").is_file())
        _ = self.calls()
        back = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
        self.assertEqual(self.calls(), [], "the rollback fetched the image again")

    def test_a_trial_image_is_installed_for_one_run_in_place_of_the_pin(self) -> None:
        self.image(DIGEST_B)
        result = self.install("", CODEGRAPH_BASE_INSTALL_IMAGE=f"{REPOSITORY}@sha256:{DIGEST_B}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_B)

    def test_only_a_legion_worker_digest_is_installed(self) -> None:
        for image in (f"{REPOSITORY}:latest", f"ghcr.io/someone/legion-worker@sha256:{DIGEST_A}",
                      f"{REPOSITORY}@sha256:{DIGEST_A[:63]}"):
            with self.subTest(image=image):
                result = self.install(image)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual((self.calls(), self.data.exists()), ([], False))

    def test_an_agent_box_gets_no_copy(self) -> None:
        """AgentBoxes are not consumers (spec R31)."""
        self.image(DIGEST_A)
        marker = self.root / "agentbox-identity"
        _ = marker.write_text("agentbox\n", encoding="utf-8")
        for env in ({"AGENTBOX_IDENTITY_FILE": str(marker)}, {"AGENTBOX_BOX": "agentbox-0123456789ab"}):
            with self.subTest(env=env):
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("agent box", result.stdout)
                self.assertEqual((self.calls(), self.data.exists()), ([], False))


if __name__ == "__main__":
    _ = unittest.main()
