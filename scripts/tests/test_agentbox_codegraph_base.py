#!/usr/bin/env python3
"""An agent box gets no CodeGraph base (dispatch://INFRA-6812, spec R31: AgentBoxes are not consumers).

The box image is FROM the session image, which is FROM the Legion worker image. Once that image carries
codegraph-base, its codegraph launcher starts a listed checkout's first index from a base in the buckets, and a box
reads the buckets as the same Google account as the host (both metadata relays serve
~/.config/agent-identity/account). The launcher runs every command as before on an image without codegraph-base
(codegraph-launcher.sh: `listed` needs libexec/codegraph-base/codegraph-base and intercept), so agentbox/Dockerfile
removes it. The box image keeps the launcher and CodeGraph's own CLI, so a box builds its per-checkout index as today.

The host's copy of the release and its store (installers/codegraph-base.sh, shims/codegraph) stay out of a box as
well: agentbox/mounts binds neither them, nor a directory that holds them, nor a directory inside them, in any spelling
of the path. scripts/agentbox binds `readlink -f "$HOME/<entry>"` for each entry, so the check joins each entry to a
HOME the same way (a leading slash, `.` and `..` included). An entry that leaves HOME counts as binding them, since it
can name the same home by another path (`../<user>/.cache`). A symlink on a host that aliases another path to the copy
or the store is out of this check's sight; no committed entry names one.

Technique: the Dockerfile's RUN instructions that name /opt/codegraph are carried out as docker would, on a stand-in
of the worker image's /opt/codegraph under a scratch root (each such instruction may name no other absolute path).
The stand-in holds codegraph-base before they run, so the check can see it go.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast

DOTFILES = Path(__file__).resolve().parents[2]
DOCKERFILE = DOTFILES / "agentbox" / "Dockerfile"
MOUNTS = DOTFILES / "agentbox" / "mounts"
OPT = "/opt/codegraph"
BASE_PATHS = ("libexec/codegraph-base/codegraph-base", "libexec/codegraph-base/intercept",
              "libexec/codegraph-base/codegraph-base.mjs", "bin/codegraph-base")
KEPT_PATHS = ("bin/codegraph", "libexec/codegraph", "libexec/codegraph-build-lock.py", "lib/dist/index.js")
HOST_ONLY = (".local/share/codegraph-base", ".cache/codegraph-shared")


HOME = "/home/user"


def binds_into(bound: str, host_only: str) -> bool:
    """True when a bind of the entry BOUND may put ~/HOST_ONLY, a directory that holds it, or a directory inside it in a
    box. The bind's source is "$HOME/BOUND" as scripts/agentbox writes it, with its `.` and `..` resolved; a source
    that is HOME itself or outside it may hold the copy or the store by another name."""
    bind, path = posixpath.normpath(f"{HOME}/{bound}"), posixpath.normpath(f"{HOME}/{host_only}")
    return not bind.startswith(HOME + "/") or bind == path or path.startswith(bind + "/") or bind.startswith(path + "/")


def instructions(dockerfile: Path) -> list[tuple[str, str]]:
    """Each instruction of DOCKERFILE as (keyword, rest), continuation lines joined and comments left out."""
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
    return [(text.split(None, 1)[0].upper(), text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "")
            for text in joined]


def stage_worker_codegraph(root: Path) -> Path:
    """A stand-in of the worker image's /opt/codegraph with codegraph-base, as worker.Dockerfile installs it."""
    opt = root / OPT.lstrip("/")
    for relative in (*BASE_PATHS, *KEPT_PATHS):
        path = opt / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o555 if "." not in path.name or path.suffix == ".py" else 0o444)
    return opt


class AgentBoxImageHasNoCodegraphBase(unittest.TestCase):
    def test_the_box_image_removes_codegraph_base_and_keeps_the_launcher_and_the_cli(self) -> None:
        runs = [rest for keyword, rest in instructions(DOCKERFILE) if keyword == "RUN" and OPT in rest]
        self.assertTrue(runs, f"{DOCKERFILE} has no RUN instruction that names {OPT}, so the box image keeps " +
                        "codegraph-base and a box would start its checkouts from the bases")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            opt = stage_worker_codegraph(root)
            self.assertEqual([p for p in BASE_PATHS if not (opt / p).exists()], [], "the stand-in lacks codegraph-base")
            for rest in runs:
                named = cast(list[str], re.findall(r"(?<![\w.$}/-])/[\w./-]+", rest))
                others = sorted({p for p in named if not p.startswith(OPT)})
                self.assertEqual(others, [], f"RUN {rest!r} names paths outside {OPT}; this test runs only those " +
                                 f"that name {OPT} alone")
                _ = subprocess.run(["/bin/sh", "-ec", rest.replace(OPT, str(opt))], check=True, timeout=60)
            self.assertEqual([p for p in BASE_PATHS if (opt / p).exists() or (opt / p).is_symlink()], [],
                             "codegraph-base is still in the box image")
            self.assertFalse((opt / "libexec" / "codegraph-base").exists(), "libexec/codegraph-base is still there")
            self.assertEqual([p for p in KEPT_PATHS if not (opt / p).is_file()], [],
                             "the box image lost the launcher or CodeGraph's CLI, so a box builds no index")

    def test_a_bind_in_any_spelling_of_the_hosts_release_or_store_counts(self) -> None:
        """The check below holds every spelling of a path, and a bind of a directory inside the store or the copy, and
        passes over the binds beside them."""
        caught = (".local/share/./codegraph-base", ".cache/codegraph-shared/bases", ".local/share/codegraph-base/",
                  ".local/share", ".cache/", "./.cache", ".local/../.local/share", ".", "/.cache/codegraph-shared",
                  "..", "../user/.cache", ".cache/../.cache/codegraph-shared", "//.local/share",
                  "../sami/.cache/codegraph-shared", "../other-user/.cache", "../../home")
        passed = (".cache/omp", ".local/share/uv", ".local/bin", ".cache/codegraph-shared-other",
                  ".local/share/codegraph", "/.cache/omp")
        for bound in caught:
            with self.subTest(bound=bound):
                self.assertTrue(any(binds_into(bound, h) for h in HOST_ONLY), f"a bind of {bound} was not caught")
        for bound in passed:
            with self.subTest(bound=bound):
                self.assertFalse(any(binds_into(bound, h) for h in HOST_ONLY), f"a bind of {bound} was caught")

    def test_no_box_binds_the_hosts_release_or_its_store(self) -> None:
        bound = [line.split()[1] for line in MOUNTS.read_text(encoding="utf-8").splitlines()
                 if len(line.split()) >= 2 and not line.lstrip().startswith("#")]
        self.assertTrue(bound, f"{MOUNTS} lists no bind, so this check read nothing")
        for host_only in HOST_ONLY:
            with self.subTest(path=host_only):
                holders = [b for b in bound if binds_into(b, host_only)]
                self.assertEqual(holders, [], f"agentbox/mounts binds ~/{host_only} into every box")


if __name__ == "__main__":
    _ = unittest.main()
