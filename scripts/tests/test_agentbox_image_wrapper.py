#!/usr/bin/env python3
"""The box image runs this tree's scripts/agent-secrets-session as its second wrapper.

A box's omp goes through two copies of scripts/agent-secrets-session: the host checkout's, which
scripts/agent-session execs, and then the copy at /opt/sami/dotfiles in the image, which the image's
omp-real execs with DOTFILES_DIR=/opt/sami/dotfiles (theorem-labs/sami devpods/omp-real). The pod
image bakes that copy from the dotfiles commit it was built with. agentbox/Dockerfile installs this
tree's file over it from the launcher's dotfiles-scripts build context, so the two copies are one
reviewed file, and test_agent_secrets_session_pod.py runs the pair. scripts/agentbox's image_tag
hashes the file, so an edit to it builds a new image at the next launch.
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
# Where theorem-labs/sami's devpods/omp-real runs the wrapper: "$DOTFILES_DIR/scripts/agent-secrets-session"
# with DOTFILES_DIR=/opt/sami/dotfiles.
IMAGE_WRAPPER = "/opt/sami/dotfiles/scripts/agent-secrets-session"
# The files image_tag reads, by their path in the tree.
IMAGE_INPUTS = (
    "agentbox/Dockerfile",
    "agentbox/entrypoint.sh",
    "agentbox/box-ssh-config",
    "agentbox/agentbox_sandbox_skips.py",
    "agentbox/pre-push-with-private-names",
    "scripts/private-names-pre-push",
    "scripts/leak-check.sh",
    "scripts/agent-secrets-session",
    # The baked gh path this image replaces, so a call that reaches it reads the same switch
    # (dispatch://INFRA-3905).
    "shims/gh",
    "scripts/public-text-gate",
    "scripts/gh-private-names",
)
# Where the pod image keeps its own copy of these dotfiles, which /opt/sami/session-gh execs.
IMAGE_DOTFILES = "/opt/sami/dotfiles"
# What a program of this tree says when it skips its check, and when it is on with no checker on
# the machine (scripts/leak-check.sh).
NOTE = "leak check off (INFRA-3905)"
ABSENT = "leak check on, but none is installed here (INFRA-3905)"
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


def image_tag(tree: Path) -> str:
    """scripts/agentbox's image_tag, run on the image inputs under tree. Sourced, the script
    defines its functions and runs nothing (its source guard)."""
    result = subprocess.run(
        ["bash", "-c", f'source "{AGENTBOX}"\nDOTFILES_DIR="$STUB_TREE" image_tag'],
        capture_output=True, text=True, check=False, timeout=60,
        env={"HOME": "/nonexistent", "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(DOTFILES), "STUB_TREE": str(tree)},
    )
    if result.returncode != 0:
        raise AssertionError(f"image_tag exited {result.returncode}: {result.stderr}")
    return result.stdout.strip()


class BoxImageWrapper(unittest.TestCase):
    def test_the_box_image_installs_this_trees_wrapper(self) -> None:
        copies = [words for words in copy_instructions(DOCKERFILE) if "--from=dotfiles-scripts" in words]
        sources = [[word for word in words[1:] if not word.startswith("--")] for words in copies]
        self.assertIn(["agent-secrets-session", IMAGE_WRAPPER], sources, copies)

    def test_the_image_copy_of_gh_decides_as_this_tree_does(self) -> None:
        """A call that reaches the image's own gh, not the mounted checkout's shim, must read the
        same switch (dispatch://INFRA-3905). Reading the Dockerfile's COPY lines back proves only
        that they were written, so this case stages them the way docker does, from the build
        contexts scripts/agentbox passes, and then RUNS the staged shim (proxy question of the
        sol-6-2 review of #920)."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage_copies(DOTFILES, root)
            staged = root / IMAGE_DOTFILES.lstrip("/") / "shims" / "gh"
            self.assertTrue(staged.is_file(), f"the image stages no gh at {IMAGE_DOTFILES}/shims/gh")
            home = root / "home"
            agent_config = home / ".config" / "gh-agent"
            agent_config.mkdir(parents=True)
            _ = (agent_config / "hosts.yml").write_text(
                "github.com:\n    oauth_token: placeholder\n", encoding="utf-8")
            _ = (agent_config / "config.yml").write_text("", encoding="utf-8")
            calls = root / "calls"
            checked = root / "checked"
            binaries = root / "bin"
            binaries.mkdir()
            gh = binaries / "gh"
            _ = gh.write_text('#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n', encoding="utf-8")
            gh.chmod(0o755)
            check = binaries / "stub-check"
            _ = check.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CHECKED"\n'
                                 + 'echo "stub check: refusing $*" >&2\nexit 3\n', encoding="utf-8")
            check.chmod(0o755)
            base = {"PATH": os.pathsep.join([str(binaries), "/usr/bin", "/bin"]), "HOME": str(home),
                    "XDG_CONFIG_HOME": str(home / ".config"), "TMPDIR": str(root),
                    "CALLS": str(calls), "CHECKED": str(checked), "OMP_SESSION_ID": SESSION,
                    "GIT_CONFIG_NOSYSTEM": "1", "KNIVES_GH_BYPASS": "1"}

            def run(**extra: str) -> subprocess.CompletedProcess[str]:
                calls.unlink(missing_ok=True)
                checked.unlink(missing_ok=True)
                return subprocess.run([str(staged), "pr", "view", "17"], capture_output=True, text=True,
                                      check=False, timeout=60, cwd=root, env={**base, **extra})

            # The committed value decides for the staged copy, through the switch staged beside it.
            # The case reads that value rather than assuming it, so a later commit that puts the
            # checks back on does not fail a case about where the staged copy reads its setting.
            committed = "off" if "DOTFILES_LEAK_CHECK_DEFAULT=off" in \
                (DOTFILES / "scripts" / "leak-check.sh").read_text(encoding="utf-8") else "on"
            default = run()
            self.assertEqual(default.returncode, 0, default.stderr)
            said = NOTE if committed == "off" else ABSENT
            self.assertEqual([line for line in default.stderr.splitlines() if line == said], [said],
                             default.stderr)
            self.assertEqual(calls.read_bytes().split(b"\0")[:-1], [b"pr", b"view", b"17"])
            self.assertFalse(checked.exists(), "the staged shim ran a check with none installed")
            # On, with no checker in the box: the staged gate says so instead of passing in silence.
            restored = run(DOTFILES_LEAK_CHECK="on")
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual([line for line in restored.stderr.splitlines() if line == ABSENT], [ABSENT],
                             restored.stderr)
            self.assertEqual(calls.read_bytes().split(b"\0")[:-1], [b"pr", b"view", b"17"])
            # On, with a checker: the staged shim runs the staged gate, which hands it the call.
            scanned = run(DOTFILES_LEAK_CHECK="on", PUBLIC_LEAK_CHECK=str(check))
            self.assertNotEqual(scanned.returncode, 0, scanned.stderr)
            self.assertIn("gh-guard pr view", checked.read_text(encoding="utf-8"))
            self.assertFalse(calls.exists(), "the staged gh ran although the check refused the call")

    def test_the_image_environment_lets_the_committed_value_restore_the_inherited_check(self) -> None:
        """The way back must be the documented one: the value in scripts/leak-check.sh, with no
        edit to this Dockerfile and no second step. The image used to clear PUBLIC_LEAK_CHECK, so
        the inherited check stayed off whatever that value said (sol-6-2 review of #920). This case
        starts a container's environment as docker would, from the base image's value through every
        ENV instruction of the Dockerfile, and runs the real hook wrapper in it at each value."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "home"
            (home / ".config").mkdir(parents=True)
            checker = root / "shared-check"
            _ = checker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CHECKED"\n'
                                   + 'echo "shared check: refusing $*" >&2\nexit 1\n', encoding="utf-8")
            checker.chmod(0o755)
            # What the pod image gives a container, before this Dockerfile's own instructions.
            inherited = image_environment(DOCKERFILE, {"PUBLIC_LEAK_CHECK": str(checker)})
            self.assertEqual(inherited.get("PUBLIC_LEAK_CHECK"), str(checker),
                             "this image erases the shared checker the base image names")
            hooks = root / "githooks"
            hooks.mkdir()
            for name, source in (("pre-push", DOTFILES / "agentbox" / "pre-push-with-private-names"),
                                 ("private-names", DOTFILES / "scripts" / "private-names-pre-push")):
                target = hooks / name
                _ = shutil.copyfile(source, target)
                target.chmod(0o755)
            switch = (DOTFILES / "scripts" / "leak-check.sh").read_text(encoding="utf-8")
            base_hook = hooks / "pre-push.base"
            _ = base_hook.write_text(
                '#!/bin/sh\ncat > /dev/null\n'
                + 'check=${PUBLIC_LEAK_CHECK:-}\n'
                + 'if [ -n "$check" ] && [ -x "$check" ]; then "$check" pre-push || exit 1; fi\n',
                encoding="utf-8")
            base_hook.chmod(0o755)
            checked = root / "checked"
            for value, refused in (("off", False), ("on", True)):
                with self.subTest(committed=value):
                    checked.unlink(missing_ok=True)
                    _ = (hooks / "leak-check.sh").write_text(
                        switch.replace("DOTFILES_LEAK_CHECK_DEFAULT=off", f"DOTFILES_LEAK_CHECK_DEFAULT={value}")
                              .replace("DOTFILES_LEAK_CHECK_DEFAULT=on", f"DOTFILES_LEAK_CHECK_DEFAULT={value}"),
                        encoding="utf-8")
                    ran = subprocess.run(
                        [str(hooks / "pre-push"), "origin", "https://github.com/theorem-labs/agent-infra.git"],
                        input=f"refs/heads/main {'0' * 40} refs/heads/main {'0' * 40}\n",
                        capture_output=True, text=True, check=False, timeout=60, cwd=root,
                        env={**inherited, "PATH": "/usr/bin:/bin", "HOME": str(home),
                             "XDG_CONFIG_HOME": str(home / ".config"), "TMPDIR": str(root),
                             "CHECKED": str(checked)})
                    if refused:
                        self.assertNotEqual(ran.returncode, 0, ran.stderr)
                        self.assertIn("pre-push", checked.read_text(encoding="utf-8"))
                    else:
                        self.assertEqual(ran.returncode, 0, ran.stderr)
                        self.assertFalse(checked.exists(), "the inherited check ran while the switch was off")

    def test_an_edit_to_the_wrapper_names_a_new_image(self) -> None:
        """Control: an edit to a file image_tag does not read keeps the tag."""
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            for name in IMAGE_INPUTS:
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                _ = shutil.copyfile(DOTFILES / name, tree / name)
            (tree / "scripts" / "unread").write_text("one\n", encoding="utf-8")
            before = image_tag(tree)
            (tree / "scripts" / "unread").write_text("two\n", encoding="utf-8")
            self.assertEqual(image_tag(tree), before)
            with (tree / "scripts" / "agent-secrets-session").open("a", encoding="utf-8") as wrapper:
                _ = wrapper.write("# an edit\n")
            self.assertNotEqual(image_tag(tree), before)


if __name__ == "__main__":
    _ = unittest.main()
