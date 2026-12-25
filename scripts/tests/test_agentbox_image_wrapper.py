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

    def test_the_box_image_replaces_the_baked_gh_path(self) -> None:
        """A call that reaches the image's own gh, not the mounted checkout's shim, must read the
        same switch: the image replaces that shim and the two programs it runs, and puts the switch
        beside them (dispatch://INFRA-3905)."""
        copied: dict[str, str] = {}
        for words in copy_instructions(DOCKERFILE):
            paths = [word for word in words[1:] if not word.startswith("--")]
            if not any(word.startswith("--from=dotfiles-") for word in words):
                continue
            destination = paths[-1]
            for source in paths[:-1]:
                copied[source] = destination if destination.endswith("/") else destination.rsplit("/", 1)[0] + "/"
        for name, destination in (("gh", f"{IMAGE_DOTFILES}/shims/"),
                                  ("public-text-gate", f"{IMAGE_DOTFILES}/scripts/"),
                                  ("gh-private-names", f"{IMAGE_DOTFILES}/scripts/"),
                                  ("leak-check.sh", f"{IMAGE_DOTFILES}/scripts/")):
            self.assertEqual(copied.get(name), destination, copied)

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
