#!/usr/bin/env python3
"""The box image runs this tree's scripts/agent-secrets-session as its second wrapper.

A box's omp goes through two copies of scripts/agent-secrets-session: the host checkout's, which
scripts/agent-session execs, and then the copy at /opt/sami/dotfiles in the image, which the image's
omp-real execs with DOTFILES_DIR=/opt/sami/dotfiles. The pod image (AGENTBOX_POD_IMAGE, from the
private overlay) bakes that copy from the dotfiles commit it was built with. agentbox/Dockerfile installs this
tree's file over it from the launcher's dotfiles-scripts build context, so the two copies are one
reviewed file, and test_agent_secrets_session_pod.py runs the pair. scripts/agentbox's image_tag
hashes the file and the pod image's name, so an edit to either builds a new image at the next
launch.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
DOCKERFILE = DOTFILES / "agentbox" / "Dockerfile"
IMAGE_WRAPPER = "/opt/sami/dotfiles/scripts/agent-secrets-session"
IMAGE_INPUTS = (
    "agentbox/Dockerfile",
    "agentbox/entrypoint.sh",
    "agentbox/box-ssh-config",
    "agentbox/agentbox_sandbox_skips.py",
    "scripts/agent-secrets-session",
    "shims/gh",
    "scripts/gh-expand-aliases",
)
IMAGE_DOTFILES = "/opt/sami/dotfiles"
POD = "example.com/pod@sha256:0001"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"


def copy_instructions(dockerfile: Path) -> list[list[str]]:
    """Each COPY instruction of dockerfile as its words, with continuation lines joined and
    comments left out."""
    joined: list[str] = []
    pending = ""
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        if not pending and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        joined.append(pending + line)
        pending = ""
    return [shlex.split(text) for text in joined if text.split()[0].upper() == "COPY"]


def image_environment(dockerfile: Path, inherited: dict[str, str]) -> dict[str, str]:
    """The environment a container of this image starts with: what the base image gave
    (INHERITED), changed by each ENV instruction of dockerfile, in order. Only the `KEY=VALUE`
    form is read, which is the only form this file uses."""
    environment = dict(inherited)
    pending = ""
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        if not pending and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        text = pending + line
        pending = ""
        words = shlex.split(text)
        if not words or words[0].upper() != "ENV":
            continue
        for word in words[1:]:
            name, _, value = word.partition("=")
            environment[name] = value
    return environment


def stage_copies(tree: Path, root: Path) -> None:
    """The Dockerfile's COPY instructions carried out under root, as docker carries them out with
    the build contexts scripts/agentbox passes it (`dotfiles-scripts=$DOTFILES_DIR/scripts`,
    `dotfiles-shims=$DOTFILES_DIR/shims`, and agentbox/ as the build's own context). A COPY from a
    stage this helper does not model is left out."""
    contexts = {"": tree / "agentbox",
                "dotfiles-scripts": tree / "scripts",
                "dotfiles-shims": tree / "shims"}
    for words in copy_instructions(DOCKERFILE):
        context = ""
        mode = 0o755
        for word in words:
            if word.startswith("--from="):
                context = word.split("=", 1)[1]
            elif word.startswith("--chmod="):
                mode = int(word.split("=", 1)[1], 8)
        source_root = contexts.get(context)
        if source_root is None:
            continue
        paths = [word for word in words[1:] if not word.startswith("--")]
        destination = paths[-1]
        for source in paths[:-1]:
            target = root / destination.lstrip("/")
            if destination.endswith("/"):
                target = target / Path(source).name
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copyfile(source_root / source, target)
            target.chmod(mode)


def run_image_tag(tree: Path, pod: str | None = POD) -> subprocess.CompletedProcess[str]:
    """scripts/agentbox's image_tag, run on the image inputs under tree, with the caller's
    AGENTBOX_POD_IMAGE set to pod (None: unset, so the overlay under tree decides). Sourced, the
    script defines its functions and runs nothing (its source guard)."""
    env = {"HOME": "/nonexistent", "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(DOTFILES), "STUB_TREE": str(tree),
           "AGENT_SECRETS_URL": "https://broker.example"}
    if pod is not None:
        env["AGENTBOX_POD_IMAGE"] = pod
    return subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\nDOTFILES_DIR="$STUB_TREE" image_tag'],
                          capture_output=True, text=True, check=False, timeout=60, env=env)


def image_tag(tree: Path, pod: str | None = POD) -> str:
    result = run_image_tag(tree, pod)
    if result.returncode != 0:
        raise AssertionError(f"image_tag exited {result.returncode}: {result.stderr}")
    return result.stdout.strip()


def image_inputs(tree: Path) -> None:
    """A copy of the image inputs under tree."""
    for name in IMAGE_INPUTS:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copyfile(DOTFILES / name, tree / name)


class BoxImageWrapper(unittest.TestCase):
    def test_the_box_image_installs_this_trees_wrapper(self) -> None:
        copies = [words for words in copy_instructions(DOCKERFILE) if "--from=dotfiles-scripts" in words]
        sources = [[word for word in words[1:] if not word.startswith("--")] for words in copies]
        self.assertIn(["agent-secrets-session", IMAGE_WRAPPER], sources, copies)

    def test_the_image_copy_of_gh_hands_a_call_to_the_real_gh(self) -> None:
        """A call that reaches the image's own gh, not the mounted checkout's shim, goes to the real
        gh as it was given, and an alias reaches it as the command it stands for: the image copies
        this tree's shim and the alias helper beside it. Reading the Dockerfile's COPY lines back
        proves only that they were written, so this case stages them the way docker does, from the
        build contexts scripts/agentbox passes, and then RUNS the staged shim. The agent config is
        the one this tree's scripts/gh-agent-config writes: the image has no copy of it, and the shim
        runs gh on no other hosts.yml."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage_copies(DOTFILES, root)
            staged = root / IMAGE_DOTFILES.lstrip("/") / "shims" / "gh"
            self.assertTrue(staged.is_file(), f"the image stages no gh at {IMAGE_DOTFILES}/shims/gh")
            home = root / "home"
            made = subprocess.run([str(DOTFILES / "scripts" / "gh-agent-config")], capture_output=True, text=True,
                                  check=False, timeout=60, env={"PATH": "/usr/bin:/bin", "HOME": str(home)})
            self.assertEqual(made.returncode, 0, made.stderr)
            agent_config = Path(made.stdout.strip())
            self.assertEqual(agent_config, home / ".config" / "gh-agent")
            calls = root / "calls"
            binaries = root / "bin"
            binaries.mkdir()
            gh = binaries / "gh"
            _ = gh.write_text('#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n', encoding="utf-8")
            gh.chmod(0o755)
            # KNIVES_GH_BYPASS hands the call to gh itself, which an agent's call reaches only with a token of its own:
            # the shim refuses an agent call that would reach GitHub with no token.
            base = {"PATH": os.pathsep.join([str(binaries), "/usr/bin", "/bin"]), "HOME": str(home),
                    "XDG_CONFIG_HOME": str(home / ".config"), "TMPDIR": str(root),
                    "CALLS": str(calls), "OMP_SESSION_ID": SESSION,
                    "GIT_CONFIG_NOSYSTEM": "1", "KNIVES_GH_BYPASS": "1", "GH_TOKEN": "caller-token"}

            for config, argv in (("", ["pr", "view", "17"]), ('{"aliases": {"pv": "pr view"}}', ["pv", "17"])):
                with self.subTest(config=config):
                    _ = (agent_config / "config.yml").write_text(config, encoding="utf-8")
                    calls.unlink(missing_ok=True)
                    ran = subprocess.run([str(staged), *argv], capture_output=True, text=True,
                                         check=False, timeout=60, cwd=root, env=base)
                    self.assertEqual(ran.returncode, 0, ran.stderr)
                    self.assertEqual(calls.read_bytes().split(b"\0")[:-1], [b"pr", b"view", b"17"])

    def test_the_image_environment_names_no_shared_checker_the_pod_image_names(self) -> None:
        """An older pod image names the shared public leak check, which is deleted, and the hook
        Legion's base installed would run it on a push, so a box must name none even if such an image is pinned
        again. This case starts a container's environment as docker would, from that image's value
        through every ENV instruction of the Dockerfile, and runs a stand-in for that inherited hook in
        it. The control runs the same hook with the checker named, so the case can see a checker
        run."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "home"
            (home / ".config").mkdir(parents=True)
            checker = root / "shared-check"
            _ = checker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CHECKED"\n'
                                   + 'echo "shared check: refusing $*" >&2\nexit 1\n', encoding="utf-8")
            checker.chmod(0o755)
            inherited = image_environment(DOCKERFILE, {"PUBLIC_LEAK_CHECK": str(checker)})
            self.assertEqual(inherited.get("PUBLIC_LEAK_CHECK"), "",
                             "this image keeps the shared checker the pod image names")
            hook = root / "pre-push"
            _ = hook.write_text(
                '#!/bin/sh\ncat > /dev/null\n'
                + 'check=${PUBLIC_LEAK_CHECK:-}\n'
                + 'if [ -n "$check" ] && [ -x "$check" ]; then "$check" pre-push || exit 1; fi\n',
                encoding="utf-8")
            hook.chmod(0o755)
            checked = root / "checked"
            for named, refused in (({}, False), ({"PUBLIC_LEAK_CHECK": str(checker)}, True)):
                with self.subTest(control=refused):
                    checked.unlink(missing_ok=True)
                    ran = subprocess.run(
                        [str(hook), "origin", "https://github.com/example-org/repo.git"],
                        input=f"refs/heads/main {'0' * 40} refs/heads/main {'0' * 40}\n",
                        capture_output=True, text=True, check=False, timeout=60, cwd=root,
                        env={**inherited, "PATH": "/usr/bin:/bin", "HOME": str(home),
                             "XDG_CONFIG_HOME": str(home / ".config"), "TMPDIR": str(root),
                             "CHECKED": str(checked), **named})
                    if refused:
                        self.assertNotEqual(ran.returncode, 0, ran.stderr)
                        self.assertIn("pre-push", checked.read_text(encoding="utf-8"))
                    else:
                        self.assertEqual(ran.returncode, 0, ran.stderr)
                        self.assertFalse(checked.exists(), "the pod image's shared checker ran in a box")

    def test_an_edit_to_each_image_input_names_a_new_image(self) -> None:
        """An edit to any file the image copies or builds from must name a new image, or a box keeps
        running the old copy. Control: an edit to a file image_tag does not read keeps the tag."""
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            image_inputs(tree)
            _ = (tree / "scripts" / "unread").write_text("one\n", encoding="utf-8")
            before = image_tag(tree)
            _ = (tree / "scripts" / "unread").write_text("two\n", encoding="utf-8")
            self.assertEqual(image_tag(tree), before)
            for name in IMAGE_INPUTS:
                with self.subTest(input=name):
                    with (tree / name).open("a", encoding="utf-8") as edited:
                        _ = edited.write("# an edit\n")
                    after = image_tag(tree)
                    self.assertNotEqual(after, before, f"an edit to {name} kept the tag")
                    before = after

    def test_the_dockerfile_names_no_pod_image_of_its_own(self) -> None:
        """The pod image is a value of the private overlay: the public Dockerfile declares the
        build argument with no default, and scripts/agentbox passes it."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn("ARG POD_IMAGE\n", text)
        self.assertNotIn("ARG POD_IMAGE=", text)
        self.assertIn('--build-arg "POD_IMAGE=$pod"', AGENTBOX.read_text(encoding="utf-8"))

    def test_a_new_pod_image_names_a_new_image(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            image_inputs(tree)
            first = image_tag(tree)
            self.assertEqual(image_tag(tree), first, "the control: the same inputs give the same tag")
            self.assertNotEqual(image_tag(tree, "example.com/pod@sha256:0002"), first)

    def test_the_pod_image_comes_from_the_overlay_when_the_caller_has_none(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            image_inputs(tree)
            env_sh = tree / ".secrets" / "dotfiles" / "env.sh"
            env_sh.parent.mkdir(parents=True)
            _ = env_sh.write_text(f"AGENTBOX_POD_IMAGE={POD}\n", encoding="utf-8")
            self.assertEqual(image_tag(tree, None), image_tag(tree, POD))
            self.assertNotEqual(image_tag(tree, None), image_tag(tree, "example.com/pod@sha256:0002"),
                                "the caller's value wins over the overlay's")

    def test_without_a_pod_image_no_tag_is_named_and_the_overlay_is_said(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            image_inputs(tree)
            result = run_image_tag(tree, None)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), "")
            self.assertIn("agentbox: no box image can be built: AGENTBOX_POD_IMAGE, the pod image it builds on, "
                          f"comes from the private overlay at {tree}/.secrets/dotfiles", result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
