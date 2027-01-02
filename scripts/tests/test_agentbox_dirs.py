#!/usr/bin/env python3
"""`agentbox new --dir PATH` gives a box a host directory instead of a clone.

50 of the 82 live sessions on a dev box on 2026-11-01 worked in a directory that is not a
repository — a lane's scratch tree, a directory of worktrees, a coordination root — so no box
could be started for them: `new` demanded a `<repo>` and worked in its clone. `--dir` names an
existing host directory, binds it read-write at its own path, and is the box's working directory
when no repo is named. It is the host's directory: shared, not cloned, and outside the box's disk
image, while the cpu, memory, pids and disk limits are set exactly as for any other box.

Technique, as test_agentbox_limits.py: source scripts/agentbox (its source guard runs nothing)
with `docker` and the other host tools stubbed first on PATH, and run cmd_new with the steps that
need a real host replaced by no-ops. The docker stub records `docker run`'s arguments.
"""

from __future__ import annotations

import os
import pwd
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
GATEWAY = "172.31.0.1"


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


DOCKER_STUB = r"""
[[ "$1" == run ]] && { shift; printf '%s\n' "$@" >"$STUB_RUN_ARGS"; }
exit 0
"""

NO_HOST = (
    "image_tag() { echo agentbox:test; }; build_image() { :; }; ensure_forwarders() { :; }\n"
    "check_box_disk_space() { :; };\n"
    f"ensure_network() {{ NETWORK_GATEWAY={GATEWAY} NETWORK_SUBNET=172.31.0.0/16; }}\n"
    "clone_checkout() { mkdir -p \"$2/.git\"; }; close_box() { :; }\n"
    "collect_start() { :; }\n"
)


class AgentboxDirs(unittest.TestCase):
    def setUp(self, fixture_parent: str = "/tmp") -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir=fixture_parent)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        (self.home / ".docker").mkdir()
        self.src = self.root / "src"
        (self.src / "repo1").mkdir(parents=True)
        self.lane = self.root / "lane"
        (self.lane / "gates").mkdir(parents=True)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        stubs = self.root / "bin"
        write_stub(stubs, "docker", DOCKER_STUB)
        for name in ("git", "sleep", "jq", "mountpoint"):
            write_stub(stubs, name, "exit 0")
        write_stub(stubs, "curl", "exit 7")
        write_stub(stubs, "agent-secrets", "echo none; exit 1")
        write_stub(self.root / "dotfiles" / "scripts", "envoy-nats-seed", "exit 1")
        (self.root / "dotfiles/scripts/agentbox-docker-snapshot").symlink_to(DOTFILES / "scripts/agentbox-docker-snapshot")
        (self.root / "dotfiles/scripts/agentbox-exec-recovery.py").symlink_to(DOTFILES / "scripts/agentbox-exec-recovery.py")
        (self.root / "dotfiles" / "agentbox").mkdir(parents=True, exist_ok=True)
        (self.root / "dotfiles" / "agentbox" / "mounts").symlink_to(DOTFILES / "agentbox" / "mounts")
        (self.root / "dotfiles" / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        (self.root / "dotfiles" / "scripts").mkdir(parents=True, exist_ok=True)
        (self.root / "dotfiles" / "scripts" / "overlay-env.sh").symlink_to(DOTFILES / "scripts" / "overlay-env.sh")
        self.run_args = self.root / "run-args"
        self.secretsd = self.root / "secretsd.sock"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.secretsd))
        self.boxes = self.root / "boxes"
        self.env = {
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(self.root / "dotfiles"),
            "AGENTBOX_SRC": str(self.src),
            "AGENT_SECRETS_URL": "https://broker.example",
            "STUB_RUN_ARGS": str(self.run_args),
            "AGENTBOX_BOXES": str(self.boxes),
            "AGENTBOX_RUN_BASE": str(self.root / "run"),
            "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
            "AGENTBOX_DISKS": str(self.root / "disks"),
            "AGENTBOX_EXITS": str(self.root / "agentbox-exits.tsv"),
            "AGENTBOX_DISK": "0",
            "AGENTBOX_DURABLE": str(self.root / "durable"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def launch(self, *options: str, prelude: str = "", command: tuple[str, ...] = ("omp",),
               **extra_env: str) -> subprocess.CompletedProcess[str]:
        """cmd_new with `options` and `command`, after `prelude`."""
        script = (f'source "{AGENTBOX}"\nSECRETSD_SOCK="{self.secretsd}"\n'
                  f'{prelude}{NO_HOST}cmd_new {" ".join(options)} -- {shlex.join(command)}\n')
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env={**self.env, **extra_env},
            check=False,
            timeout=120,
        )

    def run_args_of(self, *options: str, prelude: str = "", **extra_env: str) -> list[str]:
        result = self.launch(*options, prelude=prelude, **extra_env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.run_args.read_text(encoding="utf-8").splitlines()

    def binds_of(self, args: list[str]) -> list[str]:
        return [value for flag, value in zip(args, args[1:]) if flag == "-v"]

    def workdir_of(self, args: list[str]) -> str:
        return args[args.index("-w") + 1]

    def launch_with_disk(self, command: tuple[str, ...] = ("omp",),
                         repo: str = "repo1") -> tuple[list[str], Path]:
        stubs = self.root / "bin"
        write_stub(stubs, "truncate", 'touch "${@: -1}"')
        write_stub(stubs, "mkfs.ext4", "exit 0")
        write_stub(stubs, "sudo", '[[ "$2" != mount ]] || touch "$6/.mounted-by-test"')
        write_stub(self.root / "dotfiles" / "scripts", "omp-session-live", "exit 1")
        args = self.run_args_of(repo, command=command, AGENTBOX_DISK="1g",
                                AGENTBOX_SCRATCH=str(self.scratch))
        box_disk = self.boxes / args[args.index("--name") + 1]
        self.assertTrue((box_disk / ".mounted-by-test").is_file(), box_disk)
        return args, box_disk

    def assert_private_work_binds(self, args: list[str], box_disk: Path) -> None:
        scratch = f"/mnt/scratch/{pwd.getpwuid(os.getuid()).pw_name}"
        binds = [bind.split(":") for bind in self.binds_of(args)]
        storage = box_disk / ".agentbox-storage"
        for source, destination in ((storage / "scratch", scratch), (storage / "work", "/work")):
            self.assertEqual([bind for bind in binds if bind[1:2] == [destination]],
                             [[str(source), destination]])
        self.assertFalse(any(parts[0].startswith(f"{self.scratch}/")
                             or parts[0] in ("/mnt/scratch", scratch, str(self.scratch))
                             for parts in binds), binds)

    def test_new_box_binds_only_its_own_scratch_and_work(self) -> None:
        args, box_disk = self.launch_with_disk()
        self.assert_private_work_binds(args, box_disk)

    def test_resumed_box_binds_only_its_own_scratch_and_work(self) -> None:
        _, old_disk = self.launch_with_disk()
        args, box_disk = self.launch_with_disk(("omp", "--resume", "01234567-89ab-cdef-0123-456789abcdef"))
        self.assertNotEqual(box_disk, old_disk)
        self.assertIn("OMP_SESSION_EXCLUSIVE=1", args)
        self.assert_private_work_binds(args, box_disk)
        self.assertFalse(any(bind.split(":")[0].startswith(f"{old_disk}/")
                             or bind.split(":")[0] == str(old_disk)
                             for bind in self.binds_of(args)))

    def test_an_unlimited_box_uses_private_work_and_scratch_beside_the_images(self) -> None:
        args = self.run_args_of("--disk", "none", "repo1", AGENTBOX_SCRATCH=str(self.scratch))
        box = args[args.index("--name") + 1]
        storage = self.root / "disks" / f"{box}.storage"
        scratch = f"/mnt/scratch/{pwd.getpwuid(os.getuid()).pw_name}"
        self.assertIn(f"{storage / 'scratch'}:{scratch}", self.binds_of(args))
        self.assertIn(f"{storage / 'work'}:/work", self.binds_of(args))
        self.assertTrue((storage / "scratch").is_dir())
        self.assertTrue((storage / "work").is_dir())
        self.assertFalse((self.boxes / box / ".agentbox-storage" / "scratch").exists())

    def test_box_creates_writable_scratch_and_work_on_its_disk(self) -> None:
        _, box_disk = self.launch_with_disk()
        for path in (box_disk / ".agentbox-storage" / "scratch", box_disk / ".agentbox-storage" / "work"):
            self.assertTrue(path.is_dir(), path)
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertTrue(path.stat().st_mode & stat.S_IWUSR, path)

    def test_host_dirs_cannot_replace_the_boxs_scratch_or_work_mount(self) -> None:
        scratch = f"/mnt/scratch/{pwd.getpwuid(os.getuid()).pw_name}"
        for host_path in ("/mnt", "/mnt/scratch", scratch, f"{scratch}/session-tmp", "/work", "/work/project"):
            with self.subTest(host_path=host_path):
                self.run_args.unlink(missing_ok=True)
                result = self.launch(
                    "--dir", str(self.lane),
                    prelude=f'readlink() {{ printf "%s\\n" {shlex.quote(host_path)}; }}\n',
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"--dir '{host_path}' cannot be given to a box", result.stderr)
                self.assertFalse(self.run_args.exists())

    def test_no_bind_reaches_another_box_through_a_named_directory(self) -> None:
        neighbor = self.boxes / "agentbox-neighbor" / "home"
        neighbor.mkdir(parents=True)
        for path in (self.boxes, neighbor):
            with self.subTest(path=path):
                result = self.launch("--dir", str(path))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"--dir '{path}' cannot be given to a box", result.stderr)
                self.assertFalse(self.run_args.exists())

    def test_a_symlinked_boxes_root_still_protects_another_boxs_disk(self) -> None:
        neighbor = self.boxes / "agentbox-neighbor" / "home"
        neighbor.mkdir(parents=True)
        alias = self.root / "boxes-alias"
        alias.symlink_to(self.boxes, target_is_directory=True)
        result = self.launch("--dir", str(neighbor), AGENTBOX_BOXES=str(alias))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"--dir '{neighbor}' cannot be given to a box", result.stderr)
        self.assertFalse(self.run_args.exists())

    def test_noncanonical_repository_name_cannot_write_into_private_storage(self) -> None:
        (self.src / ".agentbox-storage").mkdir()
        result = self.launch("./.agentbox-storage")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("reserved for the box's private storage", result.stderr)
        self.assertFalse(self.run_args.exists())

    def test_automatic_checkout_mounts_skip_other_boxes_disks(self) -> None:
        neighbor = self.boxes / "agentbox-neighbor"
        (neighbor / "borrowed" / "objects").mkdir(parents=True)
        (self.src / "from-neighbor").symlink_to(neighbor)
        alternate = self.src / "repo1" / ".git" / "objects" / "info" / "alternates"
        alternate.parent.mkdir(parents=True)
        alternate.write_text(f"{neighbor}/borrowed/objects\n")
        args = self.run_args_of("--dir", str(self.lane))
        self.assertFalse(any(bind.startswith((f"{neighbor}:", f"{neighbor}/")) for bind in self.binds_of(args)))

    def test_repositories_named_scratch_or_work_do_not_become_private_bind_sources(self) -> None:
        for repo, destination in (("scratch", f"/mnt/scratch/{pwd.getpwuid(os.getuid()).pw_name}"), ("work", "/work")):
            with self.subTest(repo=repo):
                (self.src / repo).mkdir()
                args, box_disk = self.launch_with_disk(repo=repo)
                self.assertEqual(self.workdir_of(args), str(box_disk / repo))
                sources = [Path(bind.split(":")[0]) for bind in self.binds_of(args)
                           if bind.split(":")[1:2] == [destination]]
                self.assertEqual(len(sources), 1, sources)
                self.assertNotEqual(sources[0], box_disk / repo)

    def test_a_named_directory_is_bound_read_write_and_is_the_working_directory(self) -> None:
        args = self.run_args_of("--dir", str(self.lane))
        self.assertIn(f"{self.lane}:{self.lane}", self.binds_of(args))
        self.assertNotIn(f"{self.lane}:{self.lane}:ro", self.binds_of(args))
        self.assertEqual(self.workdir_of(args), str(self.lane))

    def test_gitleaks_config_is_bound_read_only_into_each_new_box(self) -> None:
        rules_dir = self.home / ".config" / "gitleaks"
        rules_dir.mkdir()
        args = self.run_args_of("--dir", str(self.lane))
        self.assertEqual([bind for bind in self.binds_of(args) if str(rules_dir) in bind],
                         [f"{rules_dir}:{rules_dir}:ro"])

    def test_every_named_directory_is_bound_and_the_first_is_the_working_directory(self) -> None:
        args = self.run_args_of("--dir", str(self.lane), "--dir", str(self.scratch))
        binds = self.binds_of(args)
        self.assertIn(f"{self.lane}:{self.lane}", binds)
        self.assertIn(f"{self.scratch}:{self.scratch}", binds)
        self.assertEqual(self.workdir_of(args), str(self.lane))

    def test_a_repo_still_wins_the_working_directory(self) -> None:
        """A box may have both: the clone it works in, and a lane tree beside it."""
        args = self.run_args_of("--dir", str(self.lane), "repo1")
        self.assertIn(f"{self.lane}:{self.lane}", self.binds_of(args))
        self.assertTrue(self.workdir_of(args).endswith("/repo1"), self.workdir_of(args))

    def test_a_directory_is_resolved_so_a_symlink_reaches_the_box_as_its_target(self) -> None:
        link = self.root / "lane-link"
        link.symlink_to(self.lane)
        args = self.run_args_of("--dir", str(link))
        self.assertIn(f"{self.lane}:{self.lane}", self.binds_of(args))
        self.assertEqual(self.workdir_of(args), str(self.lane))

    def test_the_limits_are_unchanged_for_a_box_with_no_repo(self) -> None:
        args = self.run_args_of("--dir", str(self.lane))
        for flag in ("--memory", "--memory-swap", "--cpus", "--pids-limit", "--cgroup-parent"):
            self.assertIn(flag, args, args)

    def test_a_box_still_needs_a_repo_or_a_directory(self) -> None:
        result = self.launch()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("a box needs a repo or a --dir", result.stderr)
        self.assertFalse(self.run_args.exists(), "a box started with neither")

    def test_a_directory_that_cannot_be_given_is_refused_before_any_box_starts(self) -> None:
        a_file = self.root / "a-file"
        a_file.write_text("x", encoding="utf-8")
        for path, naming in (
            (str(self.root / "absent"), "is not an existing directory"),
            (str(a_file), "is not an existing directory"),
            ("/", "the whole host filesystem"),
            (str(self.home), "would shadow the box"),
            (str(self.boxes / "agentbox-1"), "is not an existing directory"),
        ):
            with self.subTest(path):
                result = self.launch("--dir", path)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(naming, result.stderr)
                self.assertFalse(self.run_args.exists(), "a box started despite the refusal")

    def test_a_directory_inside_another_box_tree_is_refused(self) -> None:
        inside = self.boxes / "agentbox-1" / "knives"
        inside.mkdir(parents=True)
        result = self.launch("--dir", str(inside))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"--dir '{inside}' cannot be given to a box", result.stderr)
        self.assertFalse(self.run_args.exists())

    def tree_with_store(self, name: str) -> tuple[Path, Path]:
        """A checkout whose `.git/objects` is a SYMLINK to a store outside it, as five checkouts
        on a dev box are."""
        tree = self.root / name
        (tree / ".git").mkdir(parents=True)
        store = self.root / "git-objects" / name
        store.mkdir(parents=True)
        (tree / ".git" / "objects").symlink_to(store)
        return tree, store

    def test_a_named_tree_carries_the_object_store_that_lives_outside_it(self) -> None:
        """A tree is not its objects. A box given ~/src/<tree> and not
        /mnt/nvme/<user>/git-objects/<tree> answers `not a git repository` for every
        command in it (measured 2026-11-01 in box agentbox-a0875d5a6f7c). `agentbox move` has
        always followed the store; `agentbox new --dir` did not."""
        tree, store = self.tree_with_store("riscv")
        result = self.launch("--dir", str(tree))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        binds = self.binds_of(self.run_args.read_text(encoding="utf-8").splitlines())
        self.assertIn(f"{tree}:{tree}", binds)
        self.assertIn(f"{store}:{store}", binds)
        self.assertIn(str(store), result.stderr)

    def test_a_named_tree_carries_every_store_its_alternates_name(self) -> None:
        tree, store = self.tree_with_store("borrower")
        lender = self.root / "git-objects" / "lender"
        lender.mkdir(parents=True)
        (store / "info").mkdir()
        (store / "info" / "alternates").write_text(f"{lender}\n", encoding="utf-8")
        args = self.run_args_of("--dir", str(tree))
        self.assertIn(f"{lender}:{lender}", self.binds_of(args))

    def test_a_named_worktree_carries_the_checkout_it_borrows_from(self) -> None:
        """A linked worktree's `.git` is a FILE naming a git dir in another tree; without that
        tree the box has the working files and no repository."""
        owner, _ = self.tree_with_store("owner")
        gitdir = owner / ".git" / "worktrees" / "wt"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        worktree = self.root / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        binds = self.binds_of(self.run_args_of("--dir", str(worktree)))
        self.assertIn(f"{worktree}:{worktree}", binds)
        self.assertIn(f"{gitdir}:{gitdir}", binds)
        self.assertIn(f"{self.root / 'git-objects' / 'owner'}:{self.root / 'git-objects' / 'owner'}", binds)

    def test_a_directory_the_box_keeps_its_own_copy_of_is_refused_by_name(self) -> None:
        """docker refuses two mounts at one destination, so each of these ended the launch with
        `Duplicate mount point: <path>` once the box directory and its disk image already
        existed, naming neither the flag nor a fix (measured 2026-11-01). The box cannot be given
        the host's copy of any of them, so the refusal belongs at the start."""
        (self.home / ".omp" / "run").mkdir(parents=True)
        for path, naming in (
            ("/tmp", "/tmp of its own"),
            (str(self.home / ".omp" / "run"), "omp broker"),
        ):
            with self.subTest(path):
                result = self.launch("--dir", path)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"--dir '{path}' cannot be given to a box", result.stderr)
                self.assertIn(naming, result.stderr)
                self.assertFalse(self.run_args.exists(), "a box started despite the refusal")

    def test_a_directory_every_box_has_is_bound_once_and_said_so(self) -> None:
        """An explicit default shared-state entry needs no duplicate mount."""
        (self.home / ".aws").mkdir()
        for path, naming in ((str(self.home / ".aws"), "read-write"),):
            with self.subTest(path):
                result = self.launch("--dir", path)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                args = self.run_args.read_text(encoding="utf-8").splitlines()
                at_path = [b for b in self.binds_of(args) if b.split(":")[1:2] == [path]]
                self.assertEqual(at_path, [f"{path}:{path}"], at_path)
                self.assertEqual(self.workdir_of(args), path)
                self.assertIn("is not mounted again", result.stderr)
                self.assertIn(naming, result.stderr)

    def env_of(self, args: list[str]) -> dict[str, str]:
        pairs = [value.split("=", 1) for flag, value in zip(args, args[1:]) if flag == "-e" and "=" in value]
        return {name: value for name, value in pairs}

    def test_every_box_binds_the_durable_disk_whole_at_its_own_path(self) -> None:
        """Lanes put staging and caches on /mnt/durable/<user>, not /mnt/nvme. A box that bound
        only three subdirectories of it had, at /mnt/durable/<user> itself, a root-owned 0755
        directory docker made on the box's own disk: a write there was refused, and `df` showed
        /mnt/nvme's free space (KNOTCURVE, 2026-11-02 16:00Z). So the whole directory is bound,
        read-write, and the subdirectories it holds are not bound again."""
        durable = self.root / "durable"
        for sub in ("omp-sessions-moved", "nvme-cold", "src-cold"):
            (durable / sub).mkdir(parents=True)
        (durable / "src-cold" / "old-tree").mkdir()
        (self.src / "old-tree").symlink_to(durable / "src-cold" / "old-tree")
        args = self.run_args_of("--dir", str(self.lane))
        binds = self.binds_of(args)
        self.assertIn(f"{durable}:{durable}", binds)
        self.assertNotIn(f"{durable}:{durable}:ro", binds)
        self.assertEqual([b for b in binds if b.startswith(f"{durable}/")], [], binds)
        env = self.env_of(args)
        self.assertEqual(env.get("AGENTBOX_DURABLE"), str(durable))
        self.assertEqual(len(env.get("AGENTBOX_DURABLE_FS", "").split()), 4, env)

    def test_a_directory_on_the_durable_disk_is_the_working_directory_and_not_bound_twice(self) -> None:
        """docker refuses a second mount at one destination, and a --dir under the durable disk
        is already in the box through it."""
        durable = self.root / "durable"
        cache = durable / "knotcurve-pivot-cache"
        cache.mkdir(parents=True)
        result = self.launch("--dir", str(cache))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        binds = self.binds_of(args)
        self.assertEqual([b for b in binds if b.split(":")[0].startswith(str(durable))], [f"{durable}:{durable}"], binds)
        self.assertEqual(self.workdir_of(args), str(cache))
        self.assertIn("is not mounted again", result.stderr)
        self.assertIn("durable disk", result.stderr)

    def test_a_host_with_no_durable_disk_binds_none_and_says_so(self) -> None:
        args = self.run_args_of("--dir", str(self.lane))
        self.assertEqual([b for b in self.binds_of(args) if "durable" in b], [])
        self.assertEqual(self.env_of(args).get("AGENTBOX_DURABLE"), "none")

    def private_mounts(self, *lines: str, name: str = "mounts") -> None:
        """The private overlay's agentbox/mounts (or the agentbox/<name> beside it) in the
        fixture's dotfiles tree."""
        mounts = self.root / "dotfiles" / ".secrets" / "dotfiles" / "agentbox" / name
        mounts.parent.mkdir(parents=True, exist_ok=True)
        _ = mounts.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def test_an_absolute_private_allow_list_entry_is_bound_at_its_own_path(self) -> None:
        """A host path outside the home (a lane's state on a local disk) goes in the private
        overlay's agentbox/mounts as an absolute path. It is bound at its own path while it exists;
        an absent rw one whose row says `make` is made (mode 700) when only its parent exists; an
        absent rw one without `make`, like an absent ro one (even with `make`), is neither made nor
        bound; an ro one is bound read-only; an entry the host can neither show nor make is left
        out; and the parent is never bound whole."""
        disk = self.root / "nvme"
        (disk / "pkg").mkdir(parents=True)
        made = disk / "ledger"
        self.private_mounts("# a comment", f"rw {made} make", f"ro {disk / 'pkg'}", f"rw {disk / 'unmade'}",
                            f"rw {self.root / 'no-parent' / 'x'} make", f"ro {disk / 'absent'} make")
        binds = self.binds_of(self.run_args_of("--dir", str(self.lane)))
        self.assertTrue(made.is_dir())
        self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o700)
        self.assertIn(f"{made}:{made}", binds)
        self.assertIn(f"{disk / 'pkg'}:{disk / 'pkg'}:ro", binds)
        self.assertNotIn(f"{disk / 'pkg'}:{disk / 'pkg'}", binds)
        for absent in (self.root / "no-parent", disk / "unmade", disk / "absent"):
            self.assertFalse(absent.exists(), absent)
        self.assertFalse(any(name in b for b in binds for name in ("no-parent", "unmade", "absent")), binds)
        self.assertNotIn(f"{disk}:{disk}", binds)

    def test_each_mounts_file_beside_the_private_allow_list_is_read_with_it(self) -> None:
        """The overlay may split its allow-list: agentbox/mounts and each agentbox/mounts.<name>
        beside it are read together, home paths and absolute paths alike. A file of another name
        there is not an allow-list and is not read."""
        disk = self.root / "nvme"
        (disk / "from-mounts").mkdir(parents=True)
        (disk / "from-named").mkdir()
        (disk / "from-other").mkdir()
        (self.home / ".config" / "named-home").mkdir()
        self.private_mounts(f"rw {disk / 'from-mounts'}")
        self.private_mounts(f"rw {disk / 'from-named'}", "rw .config/named-home", name="mounts.work")
        self.private_mounts(f"rw {disk / 'from-other'}", name="README")
        binds = self.binds_of(self.run_args_of("--dir", str(self.lane)))
        for path in (disk / "from-mounts", disk / "from-named", self.home / ".config" / "named-home"):
            self.assertIn(f"{path}:{path}", binds)
        self.assertFalse(any("from-other" in b for b in binds), binds)

    def test_without_the_private_allow_list_no_absolute_path_is_bound(self) -> None:
        """The control: the public allow-list holds home paths alone, so a host path outside the
        home reaches a box only through the private overlay."""
        public = (DOTFILES / "agentbox" / "mounts").read_text(encoding="utf-8").splitlines()
        self.assertEqual([line for line in public if line[:3] in ("rw ", "ro ") and line[3:].startswith("/")], [])
        disk = self.root / "nvme"
        (disk / "pkg").mkdir(parents=True)
        binds = self.binds_of(self.run_args_of("--dir", str(self.lane)))
        self.assertFalse(any(b.startswith(f"{disk}") for b in binds), binds)

    def test_a_dir_naming_an_absolute_allow_list_path_is_bound_once_and_writable(self) -> None:
        """docker refuses two mounts at one destination and ends the launch, so a --dir that the
        private allow-list already gives every box read-write is not bound again."""
        key_dir = self.root / "run-user" / "keys"
        key_dir.mkdir(parents=True)
        self.private_mounts(f"rw {key_dir}")
        result = self.launch("--dir", str(self.lane), "--dir", str(key_dir))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        binds = self.binds_of(self.run_args.read_text(encoding="utf-8").splitlines())
        self.assertEqual([b for b in binds if b.split(":")[1:2] == [str(key_dir)]], [f"{key_dir}:{key_dir}"], binds)
        self.assertIn(f"gives every box {key_dir} read-write", result.stderr + result.stdout)

    def test_a_dir_above_an_absolute_allow_list_path_carries_it(self) -> None:
        """A --dir naming a directory above an entry already shows the entry at its own path."""
        parent = self.root / "nvme"
        entry = parent / "state"
        entry.mkdir(parents=True)
        self.private_mounts(f"rw {entry}")
        binds = self.binds_of(self.run_args_of("--dir", str(parent)))
        self.assertIn(f"{parent}:{parent}", binds)
        self.assertFalse(any(b.startswith(f"{entry}:") for b in binds), binds)

    def binds_at(self, binds: list[str], path: Path) -> list[str]:
        """The binds whose destination is PATH."""
        return [b for b in binds if b.split(":")[1:2] == [str(path)]]

    def test_a_read_only_entry_under_a_read_write_bind_is_bound_after_it(self) -> None:
        """An ro entry below an rw bind was left out as already shown, so the box could write it.
        Whether the rw bind is a --dir or another allow-list row, the ro entry is bound read-only
        after it, below it, where docker mounts it over the rw one. The control: an ro entry under
        no bind is bound read-only too."""
        disk = self.root / "nvme"
        pkg = disk / "pkg"
        pkg.mkdir(parents=True)
        alone = self.root / "elsewhere" / "pkg"
        alone.mkdir(parents=True)
        for parent_from in ("--dir", "row"):
            with self.subTest(parent=parent_from):
                self.private_mounts(f"ro {pkg}", f"ro {alone}", *([f"rw {disk}"] if parent_from == "row" else []))
                options = ("--dir", str(self.lane), *(("--dir", str(disk)) if parent_from == "--dir" else ()))
                binds = self.binds_of(self.run_args_of(*options))
                self.assertEqual(self.binds_at(binds, disk), [f"{disk}:{disk}"], binds)
                self.assertEqual(self.binds_at(binds, pkg), [f"{pkg}:{pkg}:ro"], binds)
                self.assertGreater(binds.index(f"{pkg}:{pkg}:ro"), binds.index(f"{disk}:{disk}"), binds)
                self.assertEqual(self.binds_at(binds, alone), [f"{alone}:{alone}:ro"], binds)

    def test_entries_are_decided_from_the_top_down_so_each_keeps_its_mode(self) -> None:
        """In any row order, an rw entry under an ro entry under an rw entry is bound three times,
        each in its own mode and after the one above it; an entry below one of its own mode is not
        bound again."""
        disk = self.root / "nvme"
        pkg, cache = disk / "pkg", disk / "pkg" / "cache"
        cache.mkdir(parents=True)
        (pkg / "docs").mkdir()
        (disk / "state" / "deeper").mkdir(parents=True)
        self.private_mounts(f"rw {cache}", f"ro {pkg / 'docs'}", f"rw {disk / 'state' / 'deeper'}", f"ro {pkg}",
                            f"rw {disk}")
        binds = self.binds_of(self.run_args_of("--dir", str(self.lane)))
        self.assertEqual([b for b in binds if b.startswith(f"{disk}")],
                         [f"{disk}:{disk}", f"{pkg}:{pkg}:ro", f"{cache}:{cache}"], binds)

    def test_one_path_named_twice_is_bound_once_and_read_only(self) -> None:
        """docker refuses a second mount at one destination and ends the launch. Read-only wins,
        being the safer: an rw row and an ro row naming one path, a home path or a host path, give
        one read-only bind, and the rw row does not make a path that is absent; an ro row naming a
        ~/src link's target turns that link's bind read-only. One path named twice in one mode is
        bound once."""
        disk = self.root / "nvme"
        for name in ("both", "twice", "linked"):
            (disk / name).mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "both").mkdir()
        (self.src / "linked").symlink_to(disk / "linked")
        self.private_mounts(f"rw {disk / 'both'}", f"rw {disk / 'twice'}", f"ro {disk / 'linked'}",
                            f"rw {disk / 'absent'} make", "rw .config/both", "rw .config/twice", "rw .config/absent")
        self.private_mounts(f"ro {disk / 'both'}/", f"rw {disk / 'twice'}", f"ro {disk / 'absent'}",
                            "ro .config/both", "rw .config/twice", "ro .config/absent", name="mounts.work")
        binds = self.binds_of(self.run_args_of("--dir", str(self.lane)))
        twice = self.home / ".config" / "twice"
        for path, mode in ((disk / "both", ":ro"), (disk / "twice", ""), (disk / "linked", ":ro"),
                           (self.home / ".config" / "both", ":ro"), (twice, "")):
            self.assertEqual(self.binds_at(binds, path), [f"{path}:{path}{mode}"], binds)
        for path in (disk / "absent", self.home / ".config" / "absent"):
            self.assertEqual(self.binds_at(binds, path), [], binds)
            self.assertFalse(path.exists(), path)

    def test_a_dir_under_a_read_only_entry_below_a_read_write_one_is_said_to_be_read_only(self) -> None:
        """The deepest entry above a --dir decides, as in the box: one under an ro entry below an
        rw entry is read-only there and is not bound again. The control: a --dir beside it, under
        the rw entry alone, is read-write."""
        disk = self.root / "nvme"
        inside, beside = disk / "pkg" / "sub", disk / "state"
        inside.mkdir(parents=True)
        beside.mkdir()
        self.private_mounts(f"rw {disk}", f"ro {disk / 'pkg'}")
        result = self.launch("--dir", str(self.lane), "--dir", str(inside), "--dir", str(beside))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        said = {path: [line for line in result.stderr.splitlines() if f"--dir '{path}' is not mounted again" in line]
                for path in (inside, beside)}
        self.assertEqual(len(said[inside]), 1, result.stderr)
        self.assertTrue(said[inside][0].endswith(f"gives every box {disk / 'pkg'} READ-ONLY"), said[inside])
        self.assertEqual(len(said[beside]), 1, result.stderr)
        self.assertTrue(said[beside][0].endswith(f"gives every box {disk} read-write"), said[beside])
        binds = self.binds_of(self.run_args.read_text(encoding="utf-8").splitlines())
        self.assertEqual(self.binds_at(binds, inside) + self.binds_at(binds, beside), [], binds)

    def test_restart_registry_check_counts_the_rows_a_box_gets(self) -> None:
        """scripts/restart-registry-check mirrors these allow-list rules (its home_allow_list), since
        sourcing this script would make directories. This pins the two to one fixture: of the paths
        the rows name, the check counts exactly those a box gets. The check runs before the launch,
        because the launch makes the rw paths it binds."""
        disk = self.root / "nvme"
        for top in (self.home, disk):
            for name in ("rw-present", "ro-present", "banned", "both-present"):
                (top / name).mkdir(parents=True, exist_ok=True)
        public = self.root / "dotfiles" / "agentbox" / "mounts"
        public.unlink()
        _ = public.write_text("rw rw-present\nrw rw-absent/\nro ro-present\nro ro-absent\nban banned\n# rw commented\n"
                              "rw .gitconfig\n", encoding="utf-8")
        self.private_mounts("rw both-present", "ro both-present", "rw both-absent", "ro both-absent",
                            f"rw {disk}/rw-present", f"rw {disk}/rw-made/ make", f"rw {disk}/rw-unmade",
                            f"rw {self.root}/no-parent/x make",
                            f"ro {disk}/ro-present", f"ro {disk}/ro-absent", f"ban {disk}/banned",
                            f"rw {disk}/both-present", f"ro {disk}/both-present", f"rw {disk}/both-absent make",
                            f"ro {disk}/both-absent")
        names = ("rw-present", "rw-absent", "rw-made", "rw-unmade", "ro-present", "ro-absent", "banned", "both-present",
                 "both-absent", "commented", ".gitconfig")
        named = {top / name for top in (self.home, disk) for name in names} | {self.root / "no-parent" / "x"}
        gets = {self.home / name for name in ("rw-present", "rw-absent", "ro-present", "both-present")} \
            | {disk / name for name in ("rw-present", "rw-made", "ro-present", "both-present")}
        load = ("import importlib.machinery, importlib.util, sys\n"
                "loader = importlib.machinery.SourceFileLoader('check', sys.argv[1])\n"
                "spec = importlib.util.spec_from_loader('check', loader)\n"
                "assert spec is not None\n"
                "module = importlib.util.module_from_spec(spec)\n"
                "loader.exec_module(module)\n"
                "print('\\n'.join(module.home_allow_list(module.private_mounts())))\n")
        counted = subprocess.run([sys.executable, "-c", load, str(DOTFILES / "scripts" / "restart-registry-check")],
                                 env=self.env, capture_output=True, text=True, check=True, timeout=60).stdout
        bound = {Path(b.split(":")[1]) for b in self.binds_of(self.run_args_of("--dir", str(self.lane))) if ":" in b}
        self.assertEqual(named & bound, gets, sorted(map(str, named & bound)))
        self.assertEqual(named & {Path(p) for p in counted.splitlines()}, gets, counted)

    def overlay(self, **values: str) -> None:
        """The private overlay's env.sh in the fixture's dotfiles tree."""
        env_sh = self.root / "dotfiles" / ".secrets" / "dotfiles" / "env.sh"
        env_sh.parent.mkdir(parents=True, exist_ok=True)
        _ = env_sh.write_text("# a comment\n" + "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")

    def test_a_box_session_takes_its_context_slack_secret_and_memory_address_from_the_overlay(self) -> None:
        """As scripts/agent-session does: the overlay's omp context and slack_post secret name
        always, over the caller's; the memory graph address from the overlay when the caller has
        none; and jj reads the overlay's config after the public one, as ~/.bashrc orders them."""
        self.overlay(OMP_DEFAULT_CONTEXT="work", SLACK_POST_SECRET_NAME="EXAMPLE:SECRET",
                     CTX_SERVER="http://ctx.example.com")
        jj = self.root / "dotfiles" / ".secrets" / "dotfiles" / "jj" / "config.toml"
        jj.parent.mkdir(parents=True)
        _ = jj.write_text("[user]\nemail = \"agent@example.com\"\n", encoding="utf-8")
        result = self.launch("--dir", str(self.lane), OMP_CONTEXT="personal", SLACK_POST_SECRET_NAME="caller-token")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        env = self.env_of(self.run_args.read_text(encoding="utf-8").splitlines())
        self.assertEqual(env.get("OMP_CONTEXT"), "work")
        self.assertEqual(env.get("SLACK_POST_SECRET_NAME"), "EXAMPLE:SECRET")
        self.assertEqual(env.get("CTX_SERVER"), "http://ctx.example.com")
        dot = self.root / "dotfiles"
        self.assertEqual(env.get("JJ_CONFIG"), f"{self.home}/.config/jj/config.toml:{dot}/.jjconfig.toml:{jj}")
        self.assertNotIn("comes from the private overlay", result.stderr)

    def test_the_callers_memory_address_wins_over_the_overlay(self) -> None:
        self.overlay(CTX_SERVER="http://ctx.example.com")
        args = self.run_args_of("--dir", str(self.lane), CTX_SERVER="http://mine.example.com")
        self.assertEqual(self.env_of(args).get("CTX_SERVER"), "http://mine.example.com")

    def test_without_the_overlay_a_box_session_leaves_each_value_out_and_says_so_once(self) -> None:
        """No committed value stands in: the context is the caller's (a bare -e), the Slack
        secret name and the memory address are not passed at all, and jj reads the public config
        alone. One line names all four."""
        result = self.launch("--dir", str(self.lane), SLACK_POST_SECRET_NAME="caller-token")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        env = self.env_of(args)
        self.assertIn(("-e", "OMP_CONTEXT"), list(zip(args, args[1:])))
        for name in ("OMP_CONTEXT", "SLACK_POST_SECRET_NAME", "CTX_SERVER"):
            self.assertNotIn(name, env, env)
        dot = self.root / "dotfiles"
        self.assertEqual(env.get("JJ_CONFIG"), f"{self.home}/.config/jj/config.toml:{dot}/.jjconfig.toml")
        said = [line for line in result.stderr.splitlines() if line.startswith("agentbox: the box session's ")]
        self.assertEqual(len(said), 1, result.stderr)
        for name in ("jj/config.toml", "OMP_DEFAULT_CONTEXT", "SLACK_POST_SECRET_NAME", "CTX_SERVER"):
            self.assertIn(name, said[0])
        self.assertIn(f"comes from the private overlay at {self.root / 'dotfiles'}/.secrets/dotfiles", said[0])

    def check_durable(self, durable: Path | None, host_fs: str | None,
                      **extra_env: str) -> subprocess.CompletedProcess[str]:
        """The box side of the doctor check, run against a directory of this host. No
        `durable` is a box whose launcher set no AGENTBOX_DURABLE at all."""
        env = {k: v for k, v in self.env.items() if k != "AGENTBOX_DURABLE"}
        if durable is not None:
            env["AGENTBOX_DURABLE"] = str(durable)
        if host_fs is not None:
            env["AGENTBOX_DURABLE_FS"] = host_fs
        env.update(extra_env)
        script = (
            f'source "{AGENTBOX}"\n'
            'ok() { echo "ok   $*"; }; fail() { echo "FAIL $*"; }\n'
            'eval "$DURABLE_CHECK"\ncheck_durable\n'
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False, timeout=60)

    def test_doctor_passes_a_durable_disk_that_is_the_host_filesystem(self) -> None:
        durable = self.root / "durable"
        durable.mkdir()
        info, fs = os.stat(durable), os.statvfs(durable)
        host = f"{info.st_dev} {fs.f_blocks} {fs.f_frsize} {fs.f_bavail}"
        result = self.check_durable(durable, host)
        self.assertRegex(result.stdout, r"(?m)^ok   durable disk .* is the host's filesystem", result.stdout + result.stderr)
        self.assertNotIn("FAIL", result.stdout)

    def test_doctor_fails_a_durable_disk_that_is_another_filesystem(self) -> None:
        """The regression this check exists for: the path is a directory on the box's own disk,
        so its device and size are not the host's."""
        durable = self.root / "durable"
        durable.mkdir()
        result = self.check_durable(durable, "0 1064991722 4096 524288000")
        self.assertIn("FAIL durable disk", result.stdout, result.stdout + result.stderr)
        self.assertIn("not the host's filesystem", result.stdout)

    def test_doctor_fails_a_box_that_predates_the_durable_disk(self) -> None:
        result = self.check_durable(None, None)
        self.assertIn("FAIL", result.stdout, result.stdout + result.stderr)
        self.assertIn("agentbox move --self", result.stdout)

    def test_doctor_notes_a_host_with_no_durable_disk(self) -> None:
        result = self.check_durable(Path("none"), None)
        self.assertNotIn("FAIL", result.stdout, result.stdout + result.stderr)
        self.assertIn("no durable disk", result.stdout)

    def test_doctor_names_the_sandbox_when_that_is_why_there_is_no_durable_disk(self) -> None:
        """A box started with --no-host-writes is given no durable disk although the host has
        one, so the note must not tell its reader to go looking for a disk on the host."""
        result = self.check_durable(Path("none"), None, AGENTBOX_NO_HOST_WRITES="1")
        self.assertNotIn("FAIL", result.stdout, result.stdout + result.stderr)
        self.assertIn("no durable disk", result.stdout)
        self.assertIn("--no-host-writes", result.stdout)
        self.assertNotIn("the host has no", result.stdout)

    def test_a_shared_working_directory_never_lends_its_session_id_to_a_box(self) -> None:
        """omp names a session directory after the cwd, so every session working in a host
        directory - the host's and every box's - writes into the same one. box_session_id must
        answer nothing rather than the newest file there: measured 2026-11-01, guessing returned
        a live host session's id, which `agentbox restart` would notify and close would use to
        release that session's knives claims."""
        sessions = self.home / ".omp" / "agent" / "sessions" / "-lane"
        sessions.mkdir(parents=True)
        (sessions / "2026-11-01T00-00-00-000Z_01a19999-0000-7000-8000-000000000000.jsonl").write_text(
            "{}\n", encoding="utf-8"
        )
        script = f'source "{AGENTBOX}"\nbox_session_id agentbox-1\n'
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, env=self.env, check=False, timeout=60
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "")

    def incident_spec(self) -> tuple[list[str], Path]:
        """01a1798a's box spec of its 2026-11-02T10:42Z move, under the fixture root: its
        working tree, the git object store and two lane trees, which still exist, and its old
        omp's TMPDIR (session-tmp/53458-LivaHYZv), which was removed when that omp exited."""
        work = self.root / "src-riscv"
        kept = [self.root / "nvme" / name for name in ("git-objects", "frac-verify", "tmp/shared-reviews")]
        gone = self.root / "nvme" / "session-tmp" / "53458-LivaHYZv"
        for path in (work, *kept, gone):
            path.mkdir(parents=True)
        gone.rmdir()
        spec: list[str] = []
        for path in (work, kept[0], kept[1], gone, kept[2]):
            spec += ["--dir", str(path)]
        return spec, gone

    def test_a_plain_launch_still_refuses_a_dir_that_does_not_exist(self) -> None:
        """What a person types is checked as before: a typo is refused, not silently dropped."""
        spec, gone = self.incident_spec()
        result = self.launch(*spec)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"--dir '{gone}' is not an existing directory", result.stderr)

    def test_a_resume_goes_on_without_a_dir_removed_since_the_spec_was_recorded(self) -> None:
        """16:23Z on 2026-11-02: the restarter resumed 01a1798a with its 10:42Z spec, `agentbox
        new` refused the gone TMPDIR, and the pane sat at a shell until a person restarted it by
        hand with the same dirs minus that one. --drop-gone-dirs is that, done by the launcher."""
        spec, gone = self.incident_spec()
        args = self.run_args_of("--drop-gone-dirs", *spec)
        binds = self.binds_of(args)
        for flag, value in zip(spec, spec[1:]):
            if flag == "--dir" and value != str(gone):
                self.assertIn(f"{value}:{value}", binds)
        self.assertFalse(any(str(gone) in bind for bind in binds), binds)
        self.assertEqual(self.workdir_of(args), spec[1])
        result = self.launch("--drop-gone-dirs", *spec)
        self.assertIn(f"--dir '{gone}' no longer exists; this resume goes on without it", result.stderr)

    def test_a_resume_whose_working_directory_is_gone_is_still_refused(self) -> None:
        """The first --dir is where the box works: without it there is nothing to resume in."""
        spec, _gone = self.incident_spec()
        Path(spec[1]).rmdir()
        result = self.launch("--drop-gone-dirs", *spec)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"--dir '{spec[1]}', the first --dir", result.stderr)
        self.assertFalse(self.run_args.exists(), "no box may start")

    def test_a_resume_goes_on_without_a_file_and_past_a_dir_the_durable_disk_covers(self) -> None:
        """2026-11-04 10:09:59Z: a re-box's spec named /mnt/durable/sami/nvme-cold/sami/tmp/cvp,
        which the durable disk's bind already covers, and /mnt/nvme/sami/tmp/codex-turns.md,
        a FILE; `agentbox new` refused the file and the session was dead for 20 minutes. The
        resume now starts: the covered path is not bound twice and the file is left out, each
        named with its reason. A plain launch still refuses the file, and a resume whose FIRST
        --dir is a file is still refused, since that is the directory the session works in."""
        work = self.root / "nvme" / "lane"
        work.mkdir(parents=True)
        covered = self.root / "durable" / "nvme-cold" / "sami" / "tmp" / "cvp"
        covered.mkdir(parents=True)
        a_file = self.root / "nvme" / "tmp" / "codex-turns.md"
        a_file.parent.mkdir(parents=True)
        a_file.write_text("x", encoding="utf-8")
        spec = ["--dir", str(work), "--dir", str(covered), "--dir", str(a_file)]
        result = self.launch("--drop-gone-dirs", *spec)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.run_args.read_text(encoding="utf-8").splitlines()
        binds = self.binds_of(args)
        self.assertEqual(self.workdir_of(args), str(work))
        self.assertIn(f"{work}:{work}", binds)
        self.assertFalse(any(str(a_file) in bind or str(covered) in bind for bind in binds), binds)
        self.assertIn(f"--dir '{covered}' is not mounted again: every box has the durable disk", result.stderr)
        self.assertIn(f"--dir '{a_file}' is not a directory (regular file); this resume goes on without it", result.stderr)
        self.run_args.unlink()
        plain = self.launch(*spec)
        self.assertNotEqual(plain.returncode, 0)
        self.assertIn(f"--dir '{a_file}' is not an existing directory", plain.stderr)
        first = self.launch("--drop-gone-dirs", "--dir", str(a_file), "--dir", str(work))
        self.assertNotEqual(first.returncode, 0)
        self.assertIn(f"--dir '{a_file}', the first --dir", first.stderr)
        self.assertFalse(self.run_args.exists(), "no box may start")

    def test_a_named_checkout_carries_its_borrowed_store(self) -> None:
        """Storage follows the selected checkout; unrelated workspace roots stay private."""
        store = self.root / "shared" / "proofs-store"
        (store / "objects").mkdir(parents=True)
        alternates = self.src / "repo1" / ".git" / "objects" / "info"
        alternates.mkdir(parents=True)
        (alternates / "alternates").write_text(f"{store}/objects\n", encoding="utf-8")
        args = self.run_args_of(f"--dir {self.src / 'repo1'}")
        self.assertIn(f"{store}:{store}", args, args)

    def test_the_key_dir_is_a_mount_of_its_own_under_no_other_bind(self) -> None:
        """A box can replace anything in a directory it has bound read-write, a link at the key
        dir's name included, and each host write into the key dir then follows that link. So the key dir (box_keydir) is bound on its own, at the path the
        box's agent-secrets client reads, and no other bind's source is the key dir or a
        directory above it. The key dir was run-user/agent-secrets before, inside the source of
        the box's /run/user/<uid>. The secretsd socket is the fixture's, so the launch does not
        depend on this host's."""
        args = self.run_args_of("--dir", str(self.lane))
        box = args[args.index("--name") + 1]
        found = subprocess.run(
            ["bash", "-c", f'source "{AGENTBOX}"\nbox_keydir "{box}"'],
            capture_output=True, text=True, env=self.env, check=True, timeout=60,
        )
        keydir = Path(found.stdout.strip())
        self.assertTrue(keydir.is_relative_to(self.root / "run" / box), keydir)
        binds = self.binds_of(args)
        holding = [b for b in binds if Path(b.split(":")[0]) in (keydir, *keydir.parents)]
        self.assertEqual(holding, [f"{keydir}:/run/user/{os.getuid()}/agent-secrets"], binds)


if __name__ == "__main__":
    unittest.main()
