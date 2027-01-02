#!/usr/bin/env python3
"""installers/codegraph-base.sh copies a Legion worker release's CodeGraph to the host for shims/codegraph.

The release is one line, LEGION_WORKER_IMAGE: empty until a legion-worker image carries codegraph-base, then its
digest. The installer copies that image's /opt/codegraph and the Node binary it runs
on to ~/.local/share/codegraph-base/<digest>/codegraph (under HOME whatever XDG_DATA_HOME says, where shims/codegraph
looks), with node a file of its own in place of the image's link to /opt/node/bin/node, checks the copy, and points
current at it. The check runs in scratch of its own, offline, with an environment of its own and the system's tools:
codegraph-base lists a scratch checkout of legion and of each work repository the private overlay names
(CODEGRAPH_BASE_REPOSITORIES), CodeGraph's CLI answers --version with a version
on that Node, the launcher's init in each of those checkouts reaches the pod step and says base-missing, and init in a
scratch checkout of another repository builds its index with stock CodeGraph. A second run changes nothing; a new pin
adds a copy and moves current; an image without codegraph-base, whose CLI, pod step or stock engine does not run, or an
agent box, gets nothing.

Technique: each case runs a copy of the installer whose pin line is the case's, beside the real installers/lib.sh,
so no case depends on the pin the repository holds. docker is a stand-in that records its calls and serves a
stand-in image from a scratch directory; DOCKER_HOOK, when set, runs after each call, and DOCKER_FAIL names a call
("rm -f") that fails. The image's codegraph-base stand-in answers classify from its config, as the real one does. Its
CodeGraph CLI is the stock wrapper's shape: it runs the bundle's node on lib/dist/bin/codegraph.js, and the stand-in
node fails as Node does when that script is missing. Its launcher needs codegraph-base's lib/intercept.mjs for the pod
step and CodeGraph's engine for stock init, and refuses a pod step that could reach the buckets, the metadata server
or a real store.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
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
[[ "${DOCKER_FAIL:-}" != "$1 ${2:-}" ]] || exit 1
case "$1 ${2:-}" in
    "image inspect") [[ -e "$FAKE_IMAGES/${3##*@sha256:}.present" ]] ;;
    "pull --quiet") : ;;
    "create "*) [[ -d "$FAKE_IMAGES/${2##*@sha256:}" ]] || exit 1; echo "ctr-${2##*@sha256:}"
        [[ -z "${DOCKER_WARN:-}" ]] || echo "WARNING: $DOCKER_WARN" >&2 ;;
    "cp ctr-"*) src="${2#ctr-}"; digest="${src%%:*}"; cp -a "$FAKE_IMAGES/$digest${src#*:}" "$3" ;;
    "rm -f") : ;;
    "image rm") : ;;
    *) echo "docker stand-in: unexpected $*" >&2; exit 64 ;;
esac
rc=$?
[[ -z "${DOCKER_HOOK:-}" ]] || "$DOCKER_HOOK" "$@"
exit "$rc"
"""

# A DOCKER_HOOK for a daemon that does not answer `docker @CALL@`: while @HOLD@ exists, that call waits, having put
# its PID in @HOLD@.started, and it makes @HOLD@.removed when it ends by itself. As the docker CLI does, INT and TERM
# end it whatever its caller ignores; HUP ends it only when its caller does not ignore HUP.
DOCKER_HOLD = """#!@PYTHON@
import os
import signal
import sys
import time

signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
if sys.argv[1:3] == "@CALL@".split():
    with open("@HOLD@.started", "w") as started:
        started.write(str(os.getpid()))
    while os.path.exists("@HOLD@"):
        time.sleep(0.05)
    open("@HOLD@.removed", "w").close()
"""

STOCK_CLI = ('#!/bin/sh\nDIR="$(cd "$(dirname "$0")/.." && pwd)"\n'
             'exec "$DIR/node" "$DIR/lib/dist/bin/codegraph.js" "$@"\n')
# Node: it caches compiled code in $TMPDIR/node-compile-cache unless NODE_DISABLE_COMPILE_CACHE=1, as the real one does
# for CodeGraph's CLI, and it fails when the script it runs is missing. --version prints the version and exits with the
# image's version_exit.
NODE = """#!/bin/sh
[ "${NODE_DISABLE_COMPILE_CACHE:-}" = 1 ] || mkdir -p "${TMPDIR:-/tmp}/node-compile-cache"
[ -f "$1" ] || { echo "Error: Cannot find module '$1'" >&2; exit 1; }
if [ "$2" = --version ]; then printf '%s\\n' "$FAKE_VERSION"; exit @VERSION_EXIT@; fi
"""
# The repositories whose checkouts start from a base (spec R7); the stand-in config lists one per line. legion is
# public; WORK stands for the work repository that the private overlay's CODEGRAPH_BASE_REPOSITORIES names.
WORK = "github.com/example-org/work-repo"
LISTED = ("github.com/cybermonklabs/legion", WORK)
# codegraph-base: it reads its config.json beside itself, or CODEGRAPH_BASE_CONFIG; classify says listed (0) for a
# checkout whose origin the config names (in any case, as the real one reads it), unlisted (10) otherwise, and error
# (2) with no config. While @HOLD@.orphan exists, the first classify of a run starts a process that ignores TERM and
# runs while @HOLD@.orphan exists, and goes on once that process has put its PID in @HOLD@.orphan.pid. While @HOLD@
# exists, classify then makes @HOLD@.held (its PID) and waits; while @HOLD@.stubborn exists too, it outlives TERM, and
# notes each TERM in @HOLD@.term.
CODEGRAPH_BASE = """#!/bin/sh
d="$(cd "$(dirname "$0")" && pwd -P)"
config="${CODEGRAPH_BASE_CONFIG:-$d/config.json}"
[ -f "$config" ] || { echo '{"state":"error"}'; exit 2; }
[ "$1" = classify ] || exit 2
if [ -e "@HOLD@.orphan" ] && [ ! -e "@HOLD@.orphan.started" ]; then
    : > "@HOLD@.orphan.started"
    sh -c 'trap "" TERM; echo "$$" > "$0.pid"; while [ -e "$0" ]; do sleep 0.1; done' "@HOLD@.orphan" &
    while [ ! -s "@HOLD@.orphan.pid" ]; do sleep 0.05; done
fi
[ ! -e "@HOLD@" ] || {
    [ ! -e "@HOLD@.stubborn" ] || trap ': > "@HOLD@.term"' TERM
    echo "$$" > "@HOLD@.held"
    while [ -e "@HOLD@" ]; do sleep 0.1; done
}
origin="$(git -C "$2" remote get-url origin 2> /dev/null)" || { echo '{"state":"unlisted"}'; exit 10; }
origin="github.com/${origin#https://github.com/}"
if grep -qix "${origin%.git}" "$config"; then echo '{"state":"listed"}'; exit 0; fi
echo '{"state":"unlisted"}'; exit 10
"""
# The Legion launcher: `init` takes the build lock under HOME and notes itself in CODEGRAPH_BUILD_CHILD_FILE. In a
# checkout that codegraph-base lists, it runs the pod step, which loads codegraph-base's lib/intercept.mjs and, with no
# base in the buckets, says @MISSING@ for the repository as the config spells it and exits 3. In any other checkout,
# and with no config, it runs stock init, a full build that needs the engine (lib/dist/index.js), makes .codegraph,
# records the functions in the checkout's .ts files when the parser (lib/node_modules/web-tree-sitter) is there, and
# sends telemetry unless DO_NOT_TRACK=1; `query` then finds those functions. The stand-in notes each full build in
# @FULL_BUILDS@ and the telemetry in @TELEMETRY@, files outside anything the check sets, so a test sees them whatever
# environment the check gives. It refuses a pod step that could reach the real buckets, the metadata server or a real
# store. While @GC_LOOP@ exists, every call starts the store's gc loop, as the release's launcher does
# (`codegraph-base gc-loop --ensure`): when the store exists and CODEGRAPH_BASES_GC_LOOP is not off, it notes the store
# in @GC_LOOP@.started, before it goes on, and starts a loop in a session of its own (setsid) that runs while @GC_LOOP@
# exists.
LAUNCHER = """#!/bin/sh
d="$(cd "$(dirname "$0")/.." && pwd -P)"
if [ -e "@GC_LOOP@" ] && [ -d "${CODEGRAPH_BASES_STORE:-/nonexistent}" ] \\
    && [ "${CODEGRAPH_BASES_GC_LOOP:-}" != off ]; then
    echo "$CODEGRAPH_BASES_STORE" >> "@GC_LOOP@.started"
    setsid sh -c 'while [ -e "$0" ]; do sleep 0.1; done' "@GC_LOOP@" "$CODEGRAPH_BASES_STORE" \\
        < /dev/null > /dev/null 2>&1 &
fi
if [ "$1" = query ]; then
    for symbol do :; done
    if grep -qx "$symbol" .codegraph/symbols 2> /dev/null; then
        printf '[{"node":{"kind":"function","name":"%s"}}]\\n' "$symbol"
    else
        echo '[]'
    fi
    exit 0
fi
if [ "$1" = init ]; then
    mkdir -p "$HOME/.local/state/codegraph" && : > "$HOME/.local/state/codegraph/build.lock"
    [ -z "${CODEGRAPH_BUILD_CHILD_FILE:-}" ] || echo "$$" >> "$CODEGRAPH_BUILD_CHILD_FILE"
    if ! "$d/libexec/codegraph-base/codegraph-base" classify "$3" > /dev/null 2>&1; then
        echo "$3" >> "@FULL_BUILDS@"
        [ "${DO_NOT_TRACK:-}" = 1 ] || : > "@TELEMETRY@"
        [ -f "$d/lib/dist/index.js" ] || { echo "Failed: Cannot find module '../index'" >&2; exit 1; }
        mkdir -p "$3/.codegraph"
        [ ! -d "$d/lib/node_modules/web-tree-sitter" ] \\
            || sed -n 's/.*function \\([A-Za-z_][A-Za-z0-9_]*\\).*/\\1/p' "$3"/*.ts \\
                > "$3/.codegraph/symbols" 2> /dev/null
        echo "Indexed 1 files" && exit 0
    fi
    if [ "${CODEGRAPH_BASES_METADATA:-}" != off ] || [ -z "${CODEGRAPH_BASES_STORE:-}" ] \\
        || [ "${CODEGRAPH_BASES_BACKEND#file://}" = "${CODEGRAPH_BASES_BACKEND:-}" ]; then
        echo "stand-in launcher: this init could reach the buckets or a real store" >&2; exit 90
    fi
    [ -f "$d/libexec/codegraph-base/lib/intercept.mjs" ] || {
        echo "Error: Cannot find module '$d/libexec/codegraph-base/lib/intercept.mjs'" >&2; exit 2; }
    origin="$(git -C "$3" remote get-url origin)"
    origin="github.com/${origin#https://github.com/}"
    repository="$(grep -ix "${origin%.git}" "${CODEGRAPH_BASE_CONFIG:-$d/libexec/codegraph-base/config.json}")"
    echo "@MISSING@ for $repository (engine 0123456789ab)" >&2
    exit 3
fi
echo "launcher $(basename "$(dirname "$d")" | cut -c1-4) $*"
"""


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def gone(pid: int, seconds: float = 10) -> bool:
    """Whether process PID ends within SECONDS."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class CodegraphBaseInstaller(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    images: Path = Path()
    log: Path = Path()
    stubs: Path = Path()
    data: Path = Path()
    overlay_env: Path = Path()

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
        # The private overlay's env.sh, which names the work repository; a case without it removes it. installers/lib.sh
        # sets DOTFILES_DIR to the installer copy's checkout, so the overlay is that checkout's .secrets/dotfiles.
        self.overlay_env = self.root / "dotfiles" / ".secrets" / "dotfiles" / "env.sh"
        self.overlay_env.parent.mkdir(parents=True)
        _ = self.overlay_env.write_text(f"CODEGRAPH_BASE_REPOSITORIES={WORK}\n", encoding="utf-8")

    def image(self, digest: str, *, with_base: bool = True, with_cli: bool = True, with_intercept: bool = True,
              with_config: bool = True, with_engine: bool = True, with_parser: bool = True, version: str = "1.6.4",
              present: bool = False, version_exit: int = 0,
              repositories: tuple[str, ...] = LISTED, missing: str = "CodeGraph base: base-missing") -> None:
        """A stand-in legion-worker image: /opt/codegraph as worker.Dockerfile lays it out, and /opt/node."""
        opt = self.images / digest / "opt"
        cg = opt / "codegraph"
        marks = {"@FULL_BUILDS@": str(self.root / "full-builds"), "@TELEMETRY@": str(self.root / "telemetry-sent"),
                 "@HOLD@": str(self.root / "hold"), "@GC_LOOP@": str(self.root / "gc-loop"), "@MISSING@": missing}
        launcher, base = LAUNCHER, CODEGRAPH_BASE
        for mark, value in marks.items():
            launcher, base = launcher.replace(mark, value), base.replace(mark, value)
        executable(cg / "bin" / "codegraph", launcher)
        executable(cg / "libexec" / "codegraph", STOCK_CLI)
        _ = (cg / "libexec" / "codegraph-build-lock.py").write_text("# lock\n", encoding="utf-8")
        if with_cli:
            executable(cg / "lib" / "dist" / "bin" / "codegraph.js", "// CodeGraph's CLI\n")
        else:
            (cg / "lib" / "dist").mkdir(parents=True)
        if with_engine:
            _ = (cg / "lib" / "dist" / "index.js").write_text("// CodeGraph's engine\n", encoding="utf-8")
        if with_parser:
            (cg / "lib" / "node_modules" / "web-tree-sitter").mkdir(parents=True)
        (cg / "node").symlink_to("/opt/node/bin/node")
        if with_base:
            executable(cg / "libexec" / "codegraph-base" / "codegraph-base", base)
            executable(cg / "libexec" / "codegraph-base" / "intercept", "#!/bin/sh\nexit 2\n")
            if with_config:
                _ = (cg / "libexec" / "codegraph-base" / "config.json").write_text(
                    "".join(f"{repository}\n" for repository in repositories), encoding="utf-8")
            if with_intercept:
                (cg / "libexec" / "codegraph-base" / "lib").mkdir(parents=True)
                _ = (cg / "libexec" / "codegraph-base" / "lib" / "intercept.mjs").write_text("// pod step\n",
                                                                                            encoding="utf-8")
            (cg / "bin" / "codegraph-base").symlink_to("../libexec/codegraph-base/codegraph-base")
        executable(opt / "node" / "bin" / "node",
                   NODE.replace("$FAKE_VERSION", version).replace("@VERSION_EXIT@", str(version_exit)))
        if present:
            (self.images / f"{digest}.present").touch()

    def installer(self, pin: str, patch: tuple[str, str] | None = None) -> Path:
        """A copy of the installer with PIN as its LEGION_WORKER_IMAGE line, beside the real lib.sh and
        scripts/overlay-env.sh. PATCH, when given, replaces its first text, which must be there, with its second."""
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(len(PIN.findall(text)), 1, "the installer has not exactly one LEGION_WORKER_IMAGE= line")
        copy = self.root / "dotfiles" / "installers" / "codegraph-base.sh"
        copy.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copy(DOTFILES / "installers" / "lib.sh", copy.parent / "lib.sh")
        (self.root / "dotfiles" / "scripts").mkdir(exist_ok=True)
        _ = shutil.copy(DOTFILES / "scripts" / "overlay-env.sh", self.root / "dotfiles" / "scripts" / "overlay-env.sh")
        if patch is not None:
            self.assertIn(patch[0], text, "the installer no longer holds the text the patch replaces")
            text = text.replace(patch[0], patch[1], 1)
        executable(copy, PIN.sub(lambda _: f"LEGION_WORKER_IMAGE={pin}", text))
        return copy

    def environment(self, **env: str) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "TMPDIR": str(self.root),
            "DOCKER_LOG": str(self.log),
            "FAKE_IMAGES": str(self.images),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "no-agentbox-identity"),
            **env,
        }

    def install(self, pin: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.installer(pin))], capture_output=True, text=True,
                              env=self.environment(**env), cwd=cwd or self.root, check=False, timeout=60)

    def calls(self) -> list[str]:
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return [call.split()[0] + " " + call.split()[1] for call in calls]

    def full_builds(self) -> list[str]:
        """The checkouts the stand-in launcher ran stock init, a full build, in."""
        builds = self.root / "full-builds"
        return builds.read_text(encoding="utf-8").splitlines() if builds.exists() else []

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
        builds = self.full_builds()
        self.assertTrue(builds and all(Path(build).name == "unlisted" for build in builds),
                        f"the check did not index only its scratch checkout of an unlisted repository: {builds}")
        self.assertFalse((self.root / "telemetry-sent").exists(), "the check sent telemetry")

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
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", None, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("agent box", result.stdout)
                self.assertEqual((self.calls(), self.data.exists()), ([], False))

    def test_an_image_whose_codegraph_cli_does_not_run_is_refused_and_current_stays(self) -> None:
        """A copy whose CLI cannot answer --version with a version (no lib/dist/bin/codegraph.js; a Node that prints
        nothing or does not run on this host) would make every host call fail, so current keeps the release it had."""
        self.image(DIGEST_A)
        self.assertEqual(self.install(f"{REPOSITORY}@sha256:{DIGEST_A}").returncode, 0)
        for name, make in (("no CLI script", lambda: self.image(DIGEST_B, with_cli=False)),
                           ("a blank version", lambda: self.image(DIGEST_B, version="   ")),
                           ("a version and exit 7", lambda: self.image(DIGEST_B, version_exit=7))):
            with self.subTest(name):
                shutil.rmtree(self.images / DIGEST_B, ignore_errors=True)
                make()
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_B}")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("--version", result.stderr)
                self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_a_release_whose_pod_step_does_not_run_is_refused_and_current_stays(self) -> None:
        """The check runs the copy's launcher on `init` in a scratch checkout of legion, offline (no metadata server,
        an empty file:// bucket, a scratch store): it must reach the pod step and say base-missing. A codegraph-base
        that lacks a module of the pod step fails there, not in a host session."""
        self.image(DIGEST_A)
        self.image(DIGEST_B, with_intercept=False)
        self.assertEqual(self.install(f"{REPOSITORY}@sha256:{DIGEST_A}").returncode, 0)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_B}")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("base-missing", result.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_the_checks_run_in_scratch_of_their_own_whatever_tmpdir_and_the_working_directory_are(self) -> None:
        """A TMPDIR that does not exist, or a working directory that is a checkout of legion, changes nothing; the
        checks leave nothing behind, not even Node's compile cache."""
        self.image(DIGEST_A)
        workdir = self.root / "legion"
        workdir.mkdir()
        _ = subprocess.run(["git", "init", "-q", str(workdir)], check=True)
        _ = subprocess.run(["git", "-C", str(workdir), "remote", "add", "origin",
                            "https://github.com/cybermonklabs/legion.git"], check=True)
        pin = f"{REPOSITORY}@sha256:{DIGEST_A}"
        _ = self.installer(pin)
        before = sorted(p.name for p in self.root.iterdir())
        result = self.install(pin, TMPDIR=str(self.root / "no-such-tmp"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        again = self.install(pin, cwd=workdir)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        markers = ("docker.log", "full-builds")  # the stand-ins' own records
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name not in markers),
                         sorted(p for p in before if p not in markers), "a check left files beside the run")
        self.assertEqual(sorted(p.name for p in workdir.iterdir()), [".git"])
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_with_no_pin_a_trial_that_is_current_is_named_and_kept(self) -> None:
        """A trial lasts until the pin moves; a run with no pin says that host sessions run the trial. A current whose
        copy is gone is not called a trial that runs: the shim passes it over."""
        self.image(DIGEST_B)
        trial = f"{REPOSITORY}@sha256:{DIGEST_B}"
        self.assertEqual(self.install("", CODEGRAPH_BASE_INSTALL_IMAGE=trial).returncode, 0)
        _ = self.calls()
        result = self.install("")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("keep the codegraph on PATH", result.stdout)
        self.assertIn(DIGEST_B, result.stdout)
        self.assertEqual((self.calls(), os.readlink(self.data / "current")), ([], DIGEST_B))
        for name, gone_copy in (("copy removed", lambda: shutil.rmtree(self.data / DIGEST_B)),
                                ("launcher a directory", lambda: (self.data / DIGEST_B / "codegraph" / "bin" /
                                                                  "codegraph").mkdir(parents=True))):
            with self.subTest(name):
                gone_copy()
                gone = self.install("")
                self.assertEqual(gone.returncode, 0, gone.stderr)
                self.assertNotIn("which host sessions run", gone.stdout)
                self.assertIn("keep the codegraph on PATH", gone.stdout)

    def test_the_checks_ignore_the_callers_git_build_and_codegraph_settings(self) -> None:
        """The checks run with an environment of their own: a caller's GIT_DIR gets no commit and no origin, the
        build lock stays out of HOME, and a caller's CODEGRAPH_BUILD_CHILD_FILE gets nothing."""
        self.image(DIGEST_A)
        repository = self.root / "callers-repository"
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True)
        _ = subprocess.run(["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@t",
                            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "mine"], check=True)
        head = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout
        child = self.root / "build-child"
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", GIT_DIR=str(repository / ".git"),
                              CODEGRAPH_BUILD_CHILD_FILE=str(child))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True,
                               check=True).stdout
        remotes = subprocess.run(["git", "-C", str(repository), "remote"], capture_output=True, text=True,
                                 check=True).stdout
        self.assertEqual((after, remotes), (head, ""), "the check committed to, or added an origin to, GIT_DIR")
        self.assertFalse(child.exists(), "the check wrote the caller's CODEGRAPH_BUILD_CHILD_FILE")
        self.assertFalse((self.home / ".local" / "state").exists(), "the check took the build lock under HOME")

    def test_a_bundle_without_its_config_is_refused_whatever_codegraph_base_config_says_and_builds_nothing(
            self) -> None:
        """Without its config.json, the launcher would run stock init, a full build that sends telemetry. A caller's
        CODEGRAPH_BASE_CONFIG does not stand in for the bundle's own, and the check builds nothing."""
        self.image(DIGEST_A, with_config=False)
        config = self.root / "config.json"
        _ = config.write_text("".join(f"{repository}\n" for repository in LISTED), encoding="utf-8")
        for env in ({}, {"CODEGRAPH_BASE_CONFIG": str(config)}):
            with self.subTest(env=env):
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", None, **env)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse(self.data.exists() and "current" in [p.name for p in self.data.iterdir()])
                self.assertFalse((self.root / "telemetry-sent").exists(), "the check sent telemetry")
                self.assertEqual(self.full_builds(), [], "the check ran stock init, a full build")

    def test_a_release_whose_stock_engine_does_not_index_is_refused_and_current_stays(self) -> None:
        """Every checkout that codegraph-base does not list runs the copy's stock CodeGraph, so the check runs init in a
        scratch checkout of an unlisted repository that holds a TypeScript function, then queries that function. A copy
        without CodeGraph's engine (lib/dist/index.js), which --version and the pod step never load, or without its
        parser, whose init still exits 0 with an empty index, fails there, not in a host session."""
        self.image(DIGEST_A)
        self.assertEqual(self.install(f"{REPOSITORY}@sha256:{DIGEST_A}").returncode, 0)
        for name, make in (("no engine", lambda: self.image(DIGEST_B, with_engine=False)),
                           ("no parser", lambda: self.image(DIGEST_B, with_parser=False))):
            with self.subTest(name):
                shutil.rmtree(self.images / DIGEST_B, ignore_errors=True)
                make()
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_B}")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("stock CodeGraph", result.stderr)
                self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_a_release_whose_config_leaves_out_a_listed_repository_is_refused(self) -> None:
        """Host sessions start checkouts of legion and of each work repository from a base (spec R7), so the check runs
        the pod step in a scratch checkout of each: a config without one of them would build that one in full."""
        for kept in LISTED:
            with self.subTest(kept=kept):
                shutil.rmtree(self.data, ignore_errors=True)
                shutil.rmtree(self.images / DIGEST_A, ignore_errors=True)
                self.image(DIGEST_A, repositories=(kept,))
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse(self.data.exists() and "current" in [p.name for p in self.data.iterdir()])

    def test_a_config_that_spells_a_repository_in_another_case_passes(self) -> None:
        """GitHub names are not case-sensitive, and codegraph-base lists a checkout whatever case its config spells the
        name in: base-missing for github.com/cybermonklabs/Legion is the pod step."""
        self.image(DIGEST_A, repositories=tuple(repository.replace("/legion", "/Legion")
                                                .replace("/work-repo", "/Work-Repo") for repository in LISTED))
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_without_the_overlay_the_check_covers_legion_alone_and_says_so_once(self) -> None:
        """The work repositories come from the private overlay. Without it, a release that lists legion alone passes
        the check, and one line says which value is missing and where it comes from."""
        self.overlay_env.unlink()
        self.image(DIGEST_A, repositories=LISTED[:1])
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
        said = [line for line in result.stderr.splitlines() if "CODEGRAPH_BASE_REPOSITORIES" in line]
        self.assertEqual(len(said), 1, result.stderr)
        self.assertIn("covers github.com/cybermonklabs/legion alone", said[0])
        self.assertIn("comes from the private overlay", said[0])

    def test_without_the_overlay_a_line_that_cannot_be_written_does_not_stop_the_run(self) -> None:
        """Without the overlay, with the installer's stderr on /dev/full or on a pipe nobody reads: the line that says
        which value is missing cannot be written, and the run still installs the copy and exits 0."""
        self.overlay_env.unlink()
        self.image(DIGEST_A, repositories=LISTED[:1])
        for name in ("/dev/full", "a pipe nobody reads"):
            with self.subTest(name):
                shutil.rmtree(self.data, ignore_errors=True)
                if name == "/dev/full":
                    stderr = os.open("/dev/full", os.O_WRONLY)
                else:
                    unread, stderr = os.pipe()
                    os.close(unread)
                try:
                    result = subprocess.run(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                            env=self.environment(), cwd=self.root, stdout=subprocess.DEVNULL,
                                            stderr=stderr, check=False, timeout=60)
                finally:
                    os.close(stderr)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)

    def test_a_work_repository_the_caller_names_wins_over_the_overlays(self) -> None:
        """A value the caller exports wins: the check then needs the caller's repository listed, not the overlay's."""
        other = "github.com/example-org/other-repo"
        self.image(DIGEST_A)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", CODEGRAPH_BASE_REPOSITORIES=other)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(other, result.stderr)
        shutil.rmtree(self.images / DIGEST_A)
        self.image(DIGEST_A, repositories=(LISTED[0], other))
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", CODEGRAPH_BASE_REPOSITORIES=other)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CODEGRAPH_BASE_REPOSITORIES", result.stderr)

    def test_work_repositories_named_like_legion_or_the_unlisted_checkout_each_get_a_checkout(self) -> None:
        """A work repository can share its last path part with legion, or with the check's own checkout of an unlisted
        repository: each listed repository still gets a scratch checkout of its own."""
        for work in ("github.com/example-org/legion", "github.com/example-org/unlisted"):
            with self.subTest(work=work):
                shutil.rmtree(self.data, ignore_errors=True)
                shutil.rmtree(self.images / DIGEST_A, ignore_errors=True)
                _ = self.overlay_env.write_text(f"CODEGRAPH_BASE_REPOSITORIES={work}\n", encoding="utf-8")
                self.image(DIGEST_A, repositories=(LISTED[0], work))
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)

    def test_a_pod_step_that_exits_3_without_saying_base_missing_is_refused(self) -> None:
        self.image(DIGEST_A, missing="CodeGraph base: cannot read the base")
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("base-missing", result.stderr)
        self.assertFalse(self.data.exists() and "current" in [p.name for p in self.data.iterdir()])

    def test_the_checks_use_the_systems_tools_not_those_earlier_on_path(self) -> None:
        """A tool in a directory before the system's on PATH, a shim or a wrapper, could read the caller's HOME or
        configuration. The checks use the system's tools, however PATH spells that directory."""
        self.image(DIGEST_A)
        marker = self.root / "wrapper-ran"
        for entry in ("shims/", "bin"):
            with self.subTest(entry=entry):
                executable(self.root / entry / "git", f'#!/bin/sh\n: > "{marker}"\nexit 1\n')
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}",
                                      PATH=f"{self.root}/{entry}:{self.stubs}:/usr/bin:/bin")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(marker.exists(), f"the check ran the git in {entry}")

    def test_a_home_inside_a_checkout_of_a_listed_repository_does_not_fail_the_check(self) -> None:
        """The directory outside any repository that the check classifies is under HOME. git looks no higher than the
        check's scratch, so a HOME that is itself a checkout of legion does not make that directory listed."""
        _ = subprocess.run(["git", "init", "-q", str(self.home)], check=True)
        _ = subprocess.run(["git", "-C", str(self.home), "remote", "add", "origin",
                            "https://github.com/cybermonklabs/legion.git"], check=True)
        self.image(DIGEST_A)
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_run_stopped_during_its_check_stops_the_check_and_leaves_no_scratch(self) -> None:
        """A run stopped by SIGTERM while a check runs, to its process group, to the installer alone, or to the
        installer between the start of the check and the moment it keeps the check's PID (a pause put there in a
        copy): the installer exits, the check's process (in the process group `timeout` makes) stops, and no scratch is
        left."""
        self.image(DIGEST_A)
        hold, held = self.root / "hold", self.root / "hold.held"
        pause = (") &\n    probe_pid=$!", ") &\n    sleep 0.5\n    probe_pid=$!")
        for target in ("process group", "installer", "installer, before the PID is kept"):
            with self.subTest(target):
                shutil.rmtree(self.data, ignore_errors=True)
                held.unlink(missing_ok=True)
                hold.touch()
                copy = self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}", pause if "before" in target else None)
                process = subprocess.Popen(["bash", str(copy)], env=self.environment(), cwd=self.root,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
                try:
                    check = self.held_check(process)
                    if target == "process group":
                        os.killpg(process.pid, signal.SIGTERM)
                    else:
                        os.kill(process.pid, signal.SIGTERM)
                    self.assertNotEqual(process.wait(timeout=10), 0)
                    self.assertTrue(gone(check), "the check's process still runs after the installer exited")
                finally:
                    hold.unlink(missing_ok=True)
                    if process.poll() is None:
                        process.kill()
                        _ = process.wait()
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), [], "the stopped run left its scratch")

    def test_a_second_stop_signal_does_not_cut_the_cleanup_short(self) -> None:
        """A check that outlives TERM is killed 10 s later (timeout -k), and a second TERM to the installer while its
        cleanup waits for that check changes nothing: the check stops, and the scratch, the staging copy and the
        container go."""
        self.image(DIGEST_A)
        hold, term, stubborn = self.root / "hold", self.root / "hold.term", self.root / "hold.stubborn"
        hold.touch()
        stubborn.touch()
        process = subprocess.Popen(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                   env=self.environment(), cwd=self.root, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            check = self.held_check(process)
            os.kill(process.pid, signal.SIGTERM)
            deadline = time.monotonic() + 10
            while not term.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(term.exists(), "the cleanup did not send the check TERM")
            os.kill(process.pid, signal.SIGTERM)
            self.assertNotEqual(process.wait(timeout=30), 0)
            self.assertTrue(gone(check), "the check's process still runs after the installer exited")
        finally:
            hold.unlink(missing_ok=True)
            stubborn.unlink(missing_ok=True)
            if process.poll() is None:
                process.kill()
                _ = process.wait()
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), [], "the stopped run left its scratch or staging")
        self.assertIn("rm -f", self.calls(), "the container was not removed")

    def test_a_stopped_check_leaves_no_process_in_its_process_group(self) -> None:
        """A check that ends on TERM but started a process that ignores it: `timeout` exits with the check, before its
        -k KILL, and the cleanup kills what is left in the process group that `timeout` made."""
        self.image(DIGEST_A)
        hold, orphan = self.root / "hold", self.root / "hold.orphan"
        hold.touch()
        orphan.touch()
        process = subprocess.Popen(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                   env=self.environment(), cwd=self.root, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            _ = self.held_check(process)
            left = self.noted_pid(self.root / "hold.orphan.pid", process)
            os.kill(process.pid, signal.SIGTERM)
            self.assertNotEqual(process.wait(timeout=10), 0)
            self.assertTrue(gone(left, 3), "a process the check started still runs after the installer exited")
        finally:
            hold.unlink(missing_ok=True)
            orphan.unlink(missing_ok=True)
            if process.poll() is None:
                process.kill()
                _ = process.wait()
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), [], "the stopped run left its scratch")

    def test_a_check_that_ends_by_itself_leaves_no_process_in_its_process_group(self) -> None:
        """A check that exits by itself (when it is done, or at its 120 s limit) but started a process that ignores
        TERM: no stop signal comes, and the installer kills what is left in the check's process group."""
        self.image(DIGEST_A)
        orphan = self.root / "hold.orphan"
        orphan.touch()
        try:
            result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
            left = int((self.root / "hold.orphan.pid").read_text(encoding="utf-8"))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(gone(left, 3), "a process the check started still runs after the installer exited")
        finally:
            orphan.unlink(missing_ok=True)

    def test_a_warning_that_cannot_be_written_does_not_cut_the_cleanup_short(self) -> None:
        """A run that worked, whose container or pulled image docker does not remove, with the installer's stderr on
        /dev/full or on a pipe nobody reads: the cleanup cannot write its warning, still makes its other docker call,
        and the run exits 0."""
        self.image(DIGEST_A)
        for name, failing in (("the container, /dev/full", "rm -f"), ("the image, a pipe nobody reads", "image rm")):
            with self.subTest(name):
                shutil.rmtree(self.data, ignore_errors=True)
                self.log.unlink(missing_ok=True)
                if name.endswith("/dev/full"):
                    stderr = os.open("/dev/full", os.O_WRONLY)
                else:
                    unread, stderr = os.pipe()
                    os.close(unread)
                try:
                    result = subprocess.run(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                            env=self.environment(DOCKER_FAIL=failing), cwd=self.root,
                                            stdout=subprocess.DEVNULL, stderr=stderr, check=False, timeout=60)
                finally:
                    os.close(stderr)
                self.assertEqual(result.returncode, 0)
                removals = [call for call in self.calls() if call in ("rm -f", "image rm")]
                self.assertEqual(removals, ["rm -f", "image rm"])
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_a_warning_docker_create_prints_with_the_container_reaches_stderr_and_cannot_stop_the_run(self) -> None:
        """docker create prints the warnings the daemon returns with the container it made (an image platform that does
        not match the host's). The warning reaches the installer's stderr; on a pipe nobody reads, it cannot stop the
        docker client after the container exists, so the run copies the CodeGraph, removes the container, and exits 0."""
        self.image(DIGEST_A)
        warning = "The requested image's platform does not match the detected host platform"
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", DOCKER_WARN=warning)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count(f"WARNING: {warning}"), 1, result.stderr)
        shutil.rmtree(self.data, ignore_errors=True)
        self.log.unlink(missing_ok=True)
        unread, stderr = os.pipe()
        os.close(unread)
        try:
            result = subprocess.run(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                    env=self.environment(DOCKER_WARN=warning), cwd=self.root,
                                    stdout=subprocess.DEVNULL, stderr=stderr, check=False, timeout=60)
        finally:
            os.close(stderr)
        self.assertEqual(result.returncode, 0)
        self.assertIn("rm -f", self.calls())
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_a_stop_signal_to_the_process_group_does_not_stop_the_cleanup_s_docker_calls(self) -> None:
        """INT or TERM to the installer's process group while the cleanup of a run that worked removes its container or
        the image it pulled (the docker CLI ends on both, whatever its caller ignores): the cleanup's docker calls run
        in a process group of their own, so both still go, and the run exits 0."""
        self.image(DIGEST_A)
        hold, started, removed = self.root / "rm", self.root / "rm.started", self.root / "rm.removed"
        for name, call, number in (("the container, INT", "rm -f", signal.SIGINT),
                                   ("the image, TERM", "image rm", signal.SIGTERM)):
            with self.subTest(name):
                shutil.rmtree(self.data, ignore_errors=True)
                started.unlink(missing_ok=True)
                removed.unlink(missing_ok=True)
                self.log.unlink(missing_ok=True)
                hold.touch()
                process = subprocess.Popen(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                           env=self.environment(DOCKER_HOOK=str(self.docker_hold(call))),
                                           cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
                try:
                    _ = self.noted_pid(started, process)
                    os.killpg(process.pid, number)
                    time.sleep(0.3)
                    hold.unlink()
                    self.assertEqual(process.wait(timeout=30), 0)
                finally:
                    hold.unlink(missing_ok=True)
                    if process.poll() is None:
                        process.kill()
                        _ = process.wait()
                self.assertTrue(removed.exists(), f"the signal stopped `docker {call}`")
                calls = self.calls()
                self.assertIn("rm -f", calls, "the container was not removed")
                self.assertIn("image rm", calls, "the image this run pulled was not removed")
                self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def test_a_docker_daemon_that_does_not_answer_holds_the_cleanup_at_most_35_s(self) -> None:
        """A `docker rm -f` in the cleanup that never returns, and a HUP to the installer's process group, which the
        cleanup ignores and so does that call (the docker CLI keeps an ignored HUP ignored): timeout stops the call
        after 30 s, and the installer says the container is left and exits."""
        self.image(DIGEST_A)
        hook, hold = self.docker_hold("rm -f"), self.root / "rm"
        hold.touch()
        process = subprocess.Popen(["bash", str(self.installer(f"{REPOSITORY}@sha256:{DIGEST_A}"))],
                                   env=self.environment(DOCKER_HOOK=str(hook)), cwd=self.root,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
        try:
            call = self.noted_pid(self.root / "rm.started", process)
            os.killpg(process.pid, signal.SIGHUP)
            try:
                _, stderr = process.communicate(timeout=50)
            except subprocess.TimeoutExpired:
                self.fail("the cleanup still waits for docker 50 s after the signal")
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn("did not remove the container", stderr)
            self.assertTrue(gone(call, 5), "the docker call still runs after the installer exited")
        finally:
            hold.unlink(missing_ok=True)
            if process.poll() is None:
                try:
                    _ = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    _ = process.communicate()
        self.assertFalse((self.root / "rm.removed").exists())
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted([DIGEST_A, "current"]))

    def docker_hold(self, call: str) -> Path:
        """DOCKER_HOLD as a hook that holds `docker CALL` while ROOT/rm exists."""
        hook = self.root / "docker-hold"
        executable(hook, DOCKER_HOLD.replace("@PYTHON@", sys.executable).replace("@HOLD@", str(self.root / "rm"))
                   .replace("@CALL@", call))
        return hook

    def held_check(self, process: subprocess.Popen[bytes]) -> int:
        """The PID of the check that the stand-in codegraph-base holds, once it is held."""
        return self.noted_pid(self.root / "hold.held", process)

    def noted_pid(self, path: Path, process: subprocess.Popen[bytes] | subprocess.Popen[str]) -> int:
        """The PID that a stand-in notes in PATH, once it has, while PROCESS runs (30 s at most)."""
        deadline = time.monotonic() + 30
        while not (path.exists() and path.read_text(encoding="utf-8").strip()) \
                and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        return int(path.read_text(encoding="utf-8"))

    def test_the_check_starts_no_store_gc_loop(self) -> None:
        """The release's launcher starts the store's gc loop on each call when the store exists, in a session of its own
        that no process-group kill reaches. The check sets CODEGRAPH_BASES_GC_LOOP=off, so no loop starts on its scratch
        store and outlives the check."""
        self.image(DIGEST_A)
        loop, started = self.root / "gc-loop", self.root / "gc-loop.started"
        loop.touch()
        try:
            result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            stores = started.read_text(encoding="utf-8").split() if started.exists() else []
            self.assertEqual(stores, [], "the check started the store's gc loop")
        finally:
            loop.unlink(missing_ok=True)

    def test_the_copy_goes_under_home_whatever_xdg_data_home_says(self) -> None:
        """shims/codegraph looks under HOME only, so a run from a pane with another XDG_DATA_HOME serves every
        session."""
        self.image(DIGEST_A)
        elsewhere = self.root / "xdg-data"
        result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", XDG_DATA_HOME=str(elsewhere))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
        self.assertFalse(elsewhere.exists())

    def test_a_copy_another_run_finished_first_is_checked_and_used_only_if_it_passes(self) -> None:
        """Two first runs at once: the one whose copy lands second finds the other's copy in place and checks it. A
        sound copy is used, leaving no staging directory; a broken one is refused and current is not made."""
        other = self.images / DIGEST_A / "opt"
        dest = self.data / DIGEST_A
        for name, broken in (("sound", ""),
                             ("without CodeGraph's CLI script", f"rm {dest}/codegraph/lib/dist/bin/codegraph.js")):
            with self.subTest(name):
                shutil.rmtree(self.data, ignore_errors=True)
                shutil.rmtree(self.images / DIGEST_A, ignore_errors=True)
                self.image(DIGEST_A)
                hook = self.root / "other-run"
                executable(hook, "\n".join((
                    "#!/bin/bash",
                    f'[[ "$1 $3" == "cp {self.data}/.staging."* && "$2" == *:/opt/node/bin/node && ! -e {dest} ]] '
                    + "|| exit 0",
                    f"mkdir -p {dest} && cp -a {other}/codegraph {dest}/codegraph",
                    f"rm {dest}/codegraph/node && cp {other}/node/bin/node {dest}/codegraph/node",
                    broken,
                    "")))
                result = self.install(f"{REPOSITORY}@sha256:{DIGEST_A}", DOCKER_HOOK=str(hook))
                names = sorted(p.name for p in self.data.iterdir())
                if broken:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(names, [DIGEST_A], "current was made, or staging was left")
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(os.readlink(self.data / "current"), DIGEST_A)
                    self.assertEqual(names, sorted([DIGEST_A, "current"]))


if __name__ == "__main__":
    _ = unittest.main()
