#!/usr/bin/env python3
"""`agentbox new --no-host-writes`: the box gets no writable host path it was not given.

A box binds three sets of host paths writable, and a harness that runs replayed or untrusted
sessions with their tools on can write through all three. On 2026-11-08 one did
(dispatch://BET-831): sandboxed copies wrote another session's hand-off log, three of one
lane's files and four folders of another's, under /home/sami/src, plus files on the durable
disk. The third surface is the one nobody names: ~/.dotfiles/agentbox/mounts binds about fifty
home paths read-write into every box, ~/.omp (every session's transcripts), ~/.ssh and
~/.local/bin among them.

The flag closes all three:
  - no /mnt/durable/<user> bind;
  - $SRC redirected to an empty per-box directory, so /home/<user>/src is unbound and
    box-private (the bind is unconditional, and an empty $SRC would hand docker `-v ":"`);
  - every home allow-list entry read-only, so the box still READS the logins it needs.

~/.omp read-only would leave omp unable to write its own transcript, so the session store
becomes a private directory under the box, as ~/.omp/run already is. ~/.config/gws read-only
would leave gwscli unable to count its requests, which gws-accounts refuses a call for, so that
entry is a private copy of the host's directory. A --dir is the explicit way back to one
writable host path, and still works.

Technique, as test_agentbox_limits.py: source scripts/agentbox with the host tools stubbed and
run cmd_new with the host steps replaced -- but keeping mount_args REAL, since it is what this
flag changes.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
AGENTBOX = DOTFILES / "scripts" / "agentbox"
GATEWAY = "172.31.0.1"
ACCOUNTS_JSON = '{"work": {"cli": "gwscli", "tiers": {"read": {"command": ["true"]}}}}\n'
TOKENS = '{"token": "stand-in"}\n'
COUNTS = "2027-02-02\tgmail\t3\n"

DOCKER_STUB = r"""
[[ "$1" == run ]] && { shift; printf '%s\n' "$@" >"$STUB_RUN_ARGS"; }
exit 0
"""

NO_HOST = (
    "image_tag() { echo agentbox:test; }; build_image() { :; }; ensure_forwarders() { :; }\n"
    f"ensure_network() {{ NETWORK_GATEWAY={GATEWAY} NETWORK_SUBNET=172.31.0.0/16; }}\n"
    "clone_checkout() { :; }; close_box() { :; }\n"
    "box_cache_mounts() { :; }\n"
    "collect_start() { :; }\n"
)


def write_stub(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AgentboxNoHostWrites(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        (self.home / ".config").mkdir(parents=True)
        self.gws = self.home / ".config" / "gws"
        (self.gws / "work").mkdir(parents=True)
        self.registry = self.root / "dotfiles" / "gws" / "accounts.json"
        self.registry.parent.mkdir(parents=True)
        self.registry.write_text(ACCOUNTS_JSON, encoding="utf-8")
        (self.gws / "accounts.json").symlink_to(self.registry)
        (self.gws / "work" / "tokens.json").write_text(TOKENS, encoding="utf-8")
        (self.gws / "work" / "gwscli-requests").write_text(COUNTS, encoding="utf-8")
        (self.home / ".omp" / "agent" / "sessions").mkdir(parents=True)
        (self.root / "src" / "repo1").mkdir(parents=True)
        self.durable = self.root / "durable"
        self.durable.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        stubs = self.root / "bin"
        write_stub(stubs, "docker", DOCKER_STUB)
        for name in ("git", "sleep"):
            write_stub(stubs, name, "exit 0")
        write_stub(stubs, "curl", "exit 7")
        write_stub(stubs, "agent-secrets", "echo none; exit 1")
        write_stub(stubs, "sudo", "exit 0")
        write_stub(stubs, "mkfs.ext4", "exit 0")
        write_stub(stubs, "df", "printf 'Avail\\n%s\\n' \"${STUB_FREE_BYTES:-1099511627776}\"")
        write_stub(stubs, "mountpoint", "exit 1")
        dot = self.root / "dotfiles"
        write_stub(dot / "scripts", "envoy-nats-seed", "exit 1")
        write_stub(dot / "scripts", "agentbox-docker-snapshot", "exit 0")
        (dot / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        (dot / "agentbox").symlink_to(DOTFILES / "agentbox")
        self.run_args = self.root / "run-args"
        self.secretsd = self.root / "secretsd.sock"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.secretsd))
        self.env = {
            "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
            "AGENTBOX_BOX": "",
            "AGENTBOX_HOST": "sami-rocqperf",
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(dot),
            "AGENTBOX_SRC": str(self.root / "src"),
            "AGENTBOX_DURABLE": str(self.durable),
            "AGENT_SECRETS_URL": "https://broker.example",
            "STUB_RUN_ARGS": str(self.run_args),
            "AGENTBOX_BOXES": str(self.root / "boxes"),
            "AGENTBOX_DISKS": str(self.root / "disks"),
            "AGENTBOX_EXITS": str(self.root / "agentbox-exits.tsv"),
            "AGENTBOX_DISK": "0",
            "AGENTBOX_RUN_BASE": str(self.root / "run"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_args_and_said(self, *options: str) -> tuple[list[str], str]:
        """Every argument of the docker run this launch would make, and what it said."""
        script = f'source "{AGENTBOX}"\nSECRETSD_SOCK="{self.secretsd}"\n{NO_HOST}cmd_new {" ".join(options)} repo1 -- omp\n'
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                env=self.env, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        return self.run_args.read_text(encoding="utf-8").splitlines(), result.stderr

    def run_args_of(self, *options: str) -> list[str]:
        """Every argument of the docker run this launch would make."""
        return self.run_args_and_said(*options)[0]

    def launch(self, *options: str) -> tuple[list[str], str]:
        """The -v arguments of the docker run this launch would make, and what it said."""
        args, said = self.run_args_and_said(*options)
        return [args[i + 1] for i, a in enumerate(args) if a == "-v" and i + 1 < len(args)], said

    def binds(self, *options: str) -> list[str]:
        """The -v arguments alone, for a test that does not read what the launch said."""
        return self.launch(*options)[0]

    def box_env(self, *options: str) -> dict[str, str]:
        """The variables the box is started with (-e NAME=VALUE)."""
        args = self.run_args_of(*options)
        pairs = [v.split("=", 1) for f, v in zip(args, args[1:]) if f == "-e" and "=" in v]
        return dict(pairs)

    @staticmethod
    def dest(bind: str) -> str:
        parts = bind.split(":")
        return parts[1] if len(parts) > 1 else ""

    def dest_binds(self, binds: list[str], destination: str) -> list[str]:
        return [b for b in binds if self.dest(b) == destination]

    def test_by_default_src_durable_and_omp_are_writable_host_paths(self) -> None:
        binds = self.binds()
        src = self.dest_binds(binds, f"{self.root}/src")
        self.assertTrue(src, f"~/src is bound by default: {binds}")
        self.assertFalse(any(b.endswith(":ro") for b in src), src)
        self.assertTrue(self.dest_binds(binds, str(self.durable)),
                        f"the durable disk is bound by default: {binds}")
        omp = self.dest_binds(binds, f"{self.home}/.omp")
        self.assertTrue(omp, f"~/.omp is bound by default: {binds}")
        self.assertFalse(any(b.endswith(":ro") for b in omp),
                         f"and writable, which is the hazard: {omp}")

    def test_by_default_the_gws_stores_are_the_hosts_own_writable_directory(self) -> None:
        """So the box and the host share one request count, and the private copy below is a change."""
        got = self.dest_binds(self.binds(), str(self.gws))
        self.assertEqual([b.split(":")[0] for b in got], [str(self.gws)], got)
        self.assertFalse(any(b.endswith(":ro") for b in got), got)

    def test_durable_is_not_bound(self) -> None:
        self.assertEqual(self.dest_binds(self.binds("--no-host-writes"), str(self.durable)), [])

    def test_home_src_is_not_bound_so_a_write_there_dies_with_the_box(self) -> None:
        binds = self.binds("--no-host-writes")
        self.assertEqual(self.dest_binds(binds, f"{self.root}/src"), [], binds)
        self.assertFalse(any(self.dest(b) == f"{self.home}/src" for b in binds), binds)

    def test_no_empty_bind_is_handed_to_docker(self) -> None:
        """An emptied $SRC would be `-v ":"`; the redirect is why it is not."""
        for b in self.binds("--no-host-writes"):
            self.assertNotIn(":" + ":", f":{b}:", b)
            self.assertTrue(b.split(":")[0], f"a bind with no source: {b!r}")

    def test_every_allow_list_entry_but_the_gws_stores_is_read_only(self) -> None:
        """The surface nobody names: ~/.omp, ~/.ssh, ~/.local/bin and the rest. The whole list is
        read here, not a sample, so the one writable exception stays one."""
        binds = self.binds("--no-host-writes")
        for path in (".omp", ".ssh", ".local/bin", ".config/gh", ".aws"):
            got = self.dest_binds(binds, f"{self.home}/{path}")
            self.assertTrue(got, f"~/{path} should still be bound, to read: {binds}")
            self.assertTrue(all(b.endswith(":ro") for b in got), f"~/{path} must be ro: {got}")
        entries = [line.split()[1] for line in
                   (DOTFILES / "agentbox" / "mounts").read_text(encoding="utf-8").splitlines()
                   if line.startswith("rw ")]
        self.assertGreater(len(entries), 20, entries)
        writable = [b for entry in entries
                    for b in self.dest_binds(binds, f"{self.home}/{entry}") if not b.endswith(":ro")]
        self.assertEqual([self.dest(b) for b in writable], [str(self.gws)], writable)

    def test_the_session_can_still_write_its_own_transcript(self) -> None:
        """A read-only ~/.omp would stop omp recording; the store is private instead."""
        binds = self.binds("--no-host-writes")
        store = self.dest_binds(binds, f"{self.home}/.omp/agent/sessions")
        self.assertTrue(store, f"no private session store: {binds}")
        self.assertFalse(any(b.endswith(":ro") for b in store), store)
        self.assertNotIn(str(self.home) + "/.omp/agent/sessions:", store[0].split(":")[0] + ":",
                         f"the store must not be the host's own: {store}")

    def test_gwscli_can_still_count_its_requests(self) -> None:
        """gws-accounts adds every gwscli call to ~/.config/gws/<account>/gwscli-requests before
        it runs the call and refuses the call when that write fails, so a read-only ~/.config/gws
        takes every Google account away from the box. The entry is a private copy instead: the
        same registry and stores to read, and counts of the box's own."""
        binds = self.binds("--no-host-writes")
        got = self.dest_binds(binds, str(self.gws))
        self.assertEqual(len(got), 1, f"~/.config/gws must be bound once: {binds}")
        source, _, *mode = got[0].split(":")
        self.assertEqual(mode, [], f"the box must be able to write its request counts: {got}")
        self.assertNotEqual(source, str(self.gws), f"the copy must not be the host's own: {got}")
        self.assertTrue(source.startswith(f"{self.root}/boxes/"), f"not under the box: {got}")
        copy = Path(source)
        self.assertTrue((copy / "accounts.json").is_symlink(), f"{copy}/accounts.json is no link")
        self.assertEqual(os.readlink(copy / "accounts.json"), str(self.registry))
        self.assertEqual((copy / "accounts.json").read_text(encoding="utf-8"), ACCOUNTS_JSON)
        self.assertEqual((copy / "work" / "tokens.json").read_text(encoding="utf-8"), TOKENS)
        (copy / "work" / "tokens.json").write_text("the box's own\n", encoding="utf-8")
        self.assertEqual((self.gws / "work" / "tokens.json").read_text(encoding="utf-8"), TOKENS)
        self.assertFalse((copy / "work" / "gwscli-requests").exists(),
                         f"the host's counts must not be copied: {list((copy / 'work').iterdir())}")
        self.assertEqual((self.gws / "work" / "gwscli-requests").read_text(encoding="utf-8"), COUNTS)

    def test_a_gws_store_kept_elsewhere_keeps_its_link_and_its_host_counter(self) -> None:
        """`cp -a` copies an account directory the host keeps elsewhere as the link it is, so a
        glob through the copy would delete the HOST's counter. The link is left as it is and
        said: the box reaches that account only where its target is bound in the box."""
        store = self.root / "elsewhere" / "work"
        store.mkdir(parents=True)
        (store / "gwscli-requests").write_text(COUNTS, encoding="utf-8")
        (store / "tokens.json").write_text(TOKENS, encoding="utf-8")
        linked = self.gws / "linked"
        linked.symlink_to(store)
        binds, said = self.launch("--no-host-writes")
        copy = Path(self.dest_binds(binds, str(self.gws))[0].split(":")[0])
        self.assertTrue((copy / "linked").is_symlink(), f"the link must be kept: {copy}")
        self.assertEqual(os.readlink(copy / "linked"), str(store))
        self.assertEqual((store / "gwscli-requests").read_text(encoding="utf-8"), COUNTS)
        self.assertIn("~/.config/gws/linked is a link to", said)
        self.assertEqual((copy / "work" / "tokens.json").read_text(encoding="utf-8"), TOKENS)
        self.assertFalse((copy / "work" / "gwscli-requests").exists(), said)

    def test_a_gws_store_linked_by_a_relative_path_is_said_too(self) -> None:
        """A relative link does not resolve from where the copy sits, so the names are read
        from the host's directory, where it does."""
        store = self.gws.parent / "gws-elsewhere"
        store.mkdir(parents=True)
        (store / "gwscli-requests").write_text(COUNTS, encoding="utf-8")
        (self.gws / "relative").symlink_to("../gws-elsewhere")
        _, said = self.launch("--no-host-writes")
        self.assertIn("~/.config/gws/relative is a link to", said)
        self.assertEqual((store / "gwscli-requests").read_text(encoding="utf-8"), COUNTS)

    def test_a_symlinked_gws_directory_is_resolved_before_it_is_copied(self) -> None:
        """~/.config/gws itself may be a link (a store the host keeps on another disk). The copy
        is of the target, so the box writes its counts in the box and not through the link."""
        elsewhere = self.root / "gws-elsewhere"
        elsewhere.mkdir()
        (elsewhere / "work").mkdir()
        (elsewhere / "work" / "gwscli-requests").write_text(COUNTS, encoding="utf-8")
        (elsewhere / "accounts.json").write_text(ACCOUNTS_JSON, encoding="utf-8")
        shutil.rmtree(self.gws)
        self.gws.symlink_to(elsewhere)
        binds = self.binds("--no-host-writes")
        got = self.dest_binds(binds, str(self.gws))
        self.assertEqual(len(got), 1, binds)
        source, _, *mode = got[0].split(":")
        self.assertEqual(mode, [], f"the box must be able to write its counts: {got}")
        self.assertTrue(source.startswith(f"{self.root}/boxes/"), f"not under the box: {got}")
        copy = Path(source)
        self.assertFalse(copy.is_symlink(), f"{copy} must be a directory of the box's own")
        self.assertEqual((copy / "accounts.json").read_text(encoding="utf-8"), ACCOUNTS_JSON)
        self.assertFalse((copy / "work" / "gwscli-requests").exists(), source)
        self.assertEqual((elsewhere / "work" / "gwscli-requests").read_text(encoding="utf-8"), COUNTS)

    def test_the_copy_is_private_and_goes_with_the_box(self) -> None:
        """It holds the host's account stores, so its directories are 0700 and it dies with the
        box: cmd_new arms close_box before mount_args runs ("its directory never outlives the
        launcher"), and close_box_dir removes the whole box tree."""
        binds = self.binds("--no-host-writes")
        copy = Path(self.dest_binds(binds, str(self.gws))[0].split(":")[0])
        home_private = copy.parents[1]
        self.assertEqual(home_private.name, "home-private", copy)
        for directory in (home_private, copy.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700, str(directory))
        self.assertEqual(sorted(path.name for path in home_private.rglob("*.partial")), [],
                         f"a staged copy was left in {home_private}")
        box = home_private.parent.name
        script = (f'source "{AGENTBOX}"\ndocker() {{ :; }}; systemctl() {{ :; }}\n'
                  f'mountpoint() {{ return 1; }}\nclose_box_dir {box}\n')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                env=self.env, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertFalse(copy.exists(), f"{copy} outlived the box")
        self.assertFalse(home_private.parent.exists(), result.stderr[-2000:])

    def test_a_named_dir_is_still_writable(self) -> None:
        """--dir is the explicit way back to one writable host path."""
        binds = self.binds("--no-host-writes", "--dir", str(self.work))
        got = self.dest_binds(binds, str(self.work))
        self.assertTrue(got, f"--dir must still be bound: {binds}")
        self.assertFalse(any(b.endswith(":ro") for b in got), got)

    def test_the_environment_variable_does_the_same(self) -> None:
        self.env["AGENTBOX_NO_HOST_WRITES"] = "1"
        self.assertEqual(self.dest_binds(self.binds(), str(self.durable)), [])

    def test_a_named_dir_the_allow_list_also_gives_is_writable(self) -> None:
        """`--dir ~/.aws` asks for one writable host path by name. Without the flag the
        allow-list's own bind is read-write and `new` says it needs no second mount; with the
        flag that same bind is read-only, so the box got the path it asked for and could not
        write it, and nothing said so."""
        aws = self.home / ".aws"
        aws.mkdir()
        plain = self.dest_binds(self.binds("--dir", str(aws)), str(aws))
        self.assertEqual(len(plain), 1, f"~/.aws is bound once by default: {plain}")
        self.assertFalse(any(b.endswith(":ro") for b in plain), plain)
        got = self.dest_binds(self.binds("--no-host-writes", "--dir", str(aws)), str(aws))
        self.assertEqual(len(got), 1, f"~/.aws must still be bound once: {got}")
        self.assertFalse(any(b.endswith(":ro") for b in got),
                         f"a named --dir must be writable: {got}")

    def test_a_named_dir_on_the_durable_disk_is_bound(self) -> None:
        """The flag's own comment sends a run whose record must survive to --dir. The durable
        disk is not bound under the flag, and `new` still answered "every box has the durable
        disk" and bound nothing, so that record went to an empty lookalike in the box."""
        lane = self.durable / "lane"
        lane.mkdir()
        self.assertEqual(self.dest_binds(self.binds("--dir", str(lane)), str(lane)), [],
                         "by default the whole durable disk is bound and covers it")
        got = self.dest_binds(self.binds("--no-host-writes", "--dir", str(lane)), str(lane))
        self.assertEqual(len(got), 1, f"--dir on the durable disk must be bound: {got}")
        self.assertFalse(any(b.endswith(":ro") for b in got), got)

    def test_a_named_tree_src_only_reaches_through_a_symlink_is_bound(self) -> None:
        """$SRC is redirected to an empty per-box directory under the flag, so neither ~/src nor
        the trees its symlinks name is in the box; both were answered "every box has it"."""
        tree = self.root / "trees" / "lane"
        tree.mkdir(parents=True)
        (self.root / "src" / "to-lane").symlink_to(tree)
        self.assertTrue(self.dest_binds(self.binds("--dir", str(tree)), str(tree)),
                        "by default the symlink in $SRC binds the tree at its own path")
        for named in (tree, self.root / "src"):
            with self.subTest(named=str(named)):
                got = self.dest_binds(self.binds("--no-host-writes", "--dir", str(named)), str(named))
                self.assertEqual(len(got), 1, f"--dir {named} must be bound: {got}")
                self.assertFalse(any(b.endswith(":ro") for b in got), got)

    def test_the_flag_is_read_before_the_dirs_it_changes(self) -> None:
        """`new --dir PATH… --no-host-writes` is the order the usage line gives, and each --dir
        was judged as it was read, so the same launch kept or dropped a path by flag order. The
        path is on the durable disk, whose answer the flag changes: an allow-list entry is
        answered the same either way and could not fail."""
        lane = self.durable / "lane"
        lane.mkdir()
        self.assertEqual(self.dest_binds(self.binds("--dir", str(lane)), str(lane)), [],
                         "without the flag the whole durable disk is bound and covers it")
        after = self.dest_binds(self.binds("--dir", str(lane), "--no-host-writes"), str(lane))
        self.assertEqual(len(after), 1, after)
        self.assertFalse(any(b.endswith(":ro") for b in after), after)

    def test_the_box_is_told_there_is_no_durable_disk(self) -> None:
        """mount_args runs in a command substitution, so emptying DURABLE_DIR there never
        reached session_env: the box was given the host's durable path, which it does not have,
        and `agentbox doctor --here` compared the box's own disk with the host's figures for a
        filesystem that is not bound."""
        self.assertEqual(self.box_env().get("AGENTBOX_DURABLE"), str(self.durable))
        box_env = self.box_env("--no-host-writes")
        self.assertEqual(box_env.get("AGENTBOX_DURABLE"), "none", box_env)
        self.assertNotIn("AGENTBOX_DURABLE_FS", box_env)

    def test_the_box_is_told_it_cannot_write_the_host(self) -> None:
        """A session in the box reads this to move again into a box with the same sandbox
        (move_self_in_box); without it a re-box handed back every path the flag took away."""
        self.assertNotIn("AGENTBOX_NO_HOST_WRITES", self.box_env())
        self.assertEqual(self.box_env("--no-host-writes").get("AGENTBOX_NO_HOST_WRITES"), "1")

    def test_the_dotfiles_checkout_is_read_only(self) -> None:
        """~/.dotfiles is what every host script and systemd user unit on this machine runs, so
        a box that can write it has code execution on the host, which is the hazard the flag
        exists for. Every box binds it read-write; under the flag it is read-only, and nothing
        in a box writes there."""
        for destination in (f"{self.home}/.dotfiles", str(self.root / "dotfiles")):
            with self.subTest(destination=destination):
                plain = self.dest_binds(self.binds(), destination)
                self.assertTrue(plain, f"bound by default: {destination}")
                self.assertFalse(any(b.endswith(":ro") for b in plain), plain)
                got = self.dest_binds(self.binds("--no-host-writes"), destination)
                self.assertTrue(got, f"still bound, to read: {destination}")
                self.assertTrue(all(b.endswith(":ro") for b in got), got)

    def box_name(self, args: list[str]) -> str:
        """The name docker is given for this box: the one directory under boxes/, disks/ and
        run/ that is this box's own."""
        name = args[args.index("--name") + 1]
        self.assertRegex(name, r"^agentbox-[0-9a-f]{12}$", name)
        return name

    def writable_host_binds(self, args: list[str]) -> list[str]:
        """Every bind the box can write whose SOURCE is a host path outside THIS box's own
        directories. The source is what decides: a destination says where the box sees a path,
        the source says whose file a write there lands in. Another box's directory under the
        same roots is a host path like any other, so only this box's own name is exempt."""
        box = self.box_name(args)
        private = [str(self.root / "boxes" / box), str(self.root / "run" / box),
                   str(self.root / "disks" / box), str(self.root / "disks" / f"{box}.storage")]
        writable = []
        for i, bind in enumerate(args):
            if (args[i - 1] if i else "") != "-v":
                continue
            parts = bind.split(":")
            if len(parts) < 2 or not parts[0].startswith("/"):
                continue
            if len(parts) > 2 and "ro" in parts[2].split(","):
                continue
            if any(parts[0] == root or parts[0].startswith(root + "/") for root in private):
                continue
            writable.append(bind)
        return writable

    def test_no_host_path_is_writable_but_the_ones_the_flag_names(self) -> None:
        """The holes this closes were each a bind nobody thought of, so the test is a sweep of
        the whole list and not a sample of the paths someone remembered. The list it is read
        against is the one the flag's own description names."""
        self.assertTrue(self.writable_host_binds(self.run_args_of()),
                        "by default a box writes host paths, which is what the flag is about")
        lane = self.durable / "lane"
        lane.mkdir()
        args = self.run_args_of("--no-host-writes", "--dir", str(self.work), "--dir", str(lane))
        named = [str(self.work), str(lane), f"{self.home}/.cache/omp/agentbox"]
        left = [b for b in self.writable_host_binds(args)
                if not any(b.split(":")[0] == p or b.split(":")[0].startswith(p + "/") for p in named)]
        self.assertEqual(left, [], f"writable host binds the flag names nowhere: {left}")
        binds = [b for i, b in enumerate(args) if (args[i - 1] if i else "") == "-v"]
        for path in named:
            got = self.dest_binds(binds, path)
            self.assertEqual(len(got), 1, f"{path}: {got}")
            self.assertFalse(got[0].endswith(":ro"), got)
        other = self.root / "boxes" / "agentbox-ffffffffffff"
        other.mkdir(parents=True, exist_ok=True)
        control = ["--name", self.box_name(args), "-v", f"{other}:{other}"]
        self.assertEqual(self.writable_host_binds(control), [f"{other}:{other}"])

    def test_the_move_channel_stays_writable_so_such_a_box_can_move(self) -> None:
        """A box that cannot write ~/.cache/omp/agentbox cannot move at all: the job its host's
        relauncher reads and the waker's log are written there (move_to_in_box,
        move_pane_command). It is the one shared host directory the flag leaves writable, and
        the rest of ~/.cache/omp is read-only under it."""
        binds = self.binds("--no-host-writes")
        channel = self.dest_binds(binds, f"{self.home}/.cache/omp/agentbox")
        self.assertEqual(len(channel), 1, f"the move channel must be bound: {binds}")
        self.assertFalse(channel[0].endswith(":ro"), channel)
        rest = self.dest_binds(binds, f"{self.home}/.cache/omp")
        self.assertTrue(rest and all(b.endswith(":ro") for b in rest), rest)
        self.assertEqual(self.dest_binds(self.binds(), f"{self.home}/.cache/omp/agentbox"), [],
                         "an ordinary box needs no bind of its own: ~/.cache/omp is writable there")

    def test_naming_the_move_channel_as_a_dir_binds_it_once(self) -> None:
        """Two binds of one destination are refused by docker, so the box never started."""
        channel = f"{self.home}/.cache/omp/agentbox"
        Path(channel).mkdir(parents=True, exist_ok=True)
        bound = self.dest_binds(self.binds("--no-host-writes", "--dir", channel), channel)
        self.assertEqual(len(bound), 1, bound)
        self.assertFalse(bound[0].endswith(":ro"), bound)

    def test_no_bind_is_made_malformed_and_no_other_argument_is_touched(self) -> None:
        """The pass walks the finished argument list, where a word is not always a bind: a
        `--device /dev/kvm:/dev/kvm` value, an anonymous volume and a bind that already carries
        options (`:rslave`, `:z`) all read as `src:dst` to a plain pattern, and
        `/dev/kvm:/dev/kvm:ro` or `src:dst:rw:ro` is a value docker refuses. The real launch
        first, then the pass itself with the words a later change could add."""
        args = self.run_args_of("--no-host-writes")
        self.assertIn("/var/lib/docker", args, "the anonymous volume is left as it is")
        for i, word in enumerate(args):
            if (args[i - 1] if i else "") != "-v":
                self.assertFalse(word.endswith(":ro") or word.endswith(",ro"),
                                 f"a word that is not a bind was given a mode: {word}")
                continue
            parts = word.split(":")
            self.assertLessEqual(len(parts), 3, f"a bind with four fields: {word}")
            if len(parts) == 3:
                options = parts[2].split(",")
                self.assertEqual(options.count("ro"), 1, f"ro not once: {word}")
                self.assertNotIn("rw", options, f"rw beside ro is a mode docker refuses: {word}")
                for option in options:
                    self.assertRegex(option, r"^[a-z]+$", f"a mangled option field: {word}")
        script = (f'source "{AGENTBOX}"\n'
                  'a=(--device /dev/kvm:/dev/kvm -v /h/keep:/h/keep -v /h/other:/h/other'
                  ' -v /h/opt:/h/opt:rslave -v /h/already:/h/already:ro -v /h/rw:/h/rw:rw'
                  ' -v /h/rwz:/h/rwz:rw,z -v /var/lib/docker'
                  ' --hostname agentbox-0123456789ab)\n'
                  'read_only_host_binds /h/keep\nprintf "%s\\n" "${a[@]}"\n')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                env=self.env, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertEqual(result.stdout.split("\n")[:15], [
            "--device", "/dev/kvm:/dev/kvm",
            "-v", "/h/keep:/h/keep",
            "-v", "/h/other:/h/other:ro",
            "-v", "/h/opt:/h/opt:rslave,ro",
            "-v", "/h/already:/h/already:ro",
            "-v", "/h/rw:/h/rw:ro",
            "-v", "/h/rwz:/h/rwz:z,ro",
            "-v",
        ], result.stdout)
        self.assertIn("/var/lib/docker\n--hostname\nagentbox-0123456789ab", result.stdout)
        refused = subprocess.run(
            ["bash", "-c", f'source "{AGENTBOX}"\n'
                           'a=(--mount type=bind,source=/h/m,target=/h/m)\nread_only_host_binds /h/keep\n'],
            capture_output=True, text=True, env=self.env, check=False, timeout=120)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("cannot read a --mount argument", refused.stderr)

    def test_a_mount_added_for_another_reason_is_read_only(self) -> None:
        """The pass kept every BOX_MOUNTS entry writable, and that list is not only what --dir
        brought: a later box_add_mount of shared host state would then be writable in such a
        box, which is the claim the pass exists to make false. Only the --dir mounts are kept."""
        shared = self.root / "shared-state"
        shared.mkdir()
        hook = ('eval "$(declare -f set_disk_bytes | sed \'1s/set_disk_bytes/nhw_orig_set_disk_bytes/\')"\n'
                f'set_disk_bytes() {{ box_add_mount "{shared}"; nhw_orig_set_disk_bytes "$@"; }}\n')
        for opts, ro in (("", False), ("--no-host-writes", True)):
            with self.subTest(opts=opts):
                script = (f'source "{AGENTBOX}"\nSECRETSD_SOCK="{self.secretsd}"\n{NO_HOST}{hook}'
                          f'cmd_new {opts} repo1 -- omp\n')
                result = subprocess.run(["bash", "-c", script], capture_output=True,
                                        text=True, env=self.env, check=False, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr[-3000:])
                args = self.run_args.read_text(encoding="utf-8").splitlines()
                binds = [b for i, b in enumerate(args) if (args[i - 1] if i else "") == "-v"]
                got = self.dest_binds(binds, str(shared))
                self.assertEqual(len(got), 1, got)
                self.assertEqual(got[0].endswith(":ro"), ro, got)

    def test_shared_state_a_box_writes_is_not_given_to_such_a_box(self) -> None:
        """disk-gate's state and the N6 farm's work root are shared host state a box WRITES;
        read-only, the gate fails on its lock and a farm run at its first write. A sandboxed box
        gets neither, and writes its own copy inside its disk."""
        gate = self.root / "nvme" / "scratch" / "disk-gate"
        n6 = self.root / "nvme" / "ossv-n6"
        gate.parent.mkdir(parents=True)
        self.env["AGENTBOX_GATE_STATE"] = str(gate)
        self.env["AGENTBOX_N6_WORK"] = str(n6)
        for path in (gate, n6):
            with self.subTest(path=str(path)):
                plain = self.dest_binds(self.binds(), str(path))
                self.assertEqual(len(plain), 1, f"an ordinary box gets it: {plain}")
                self.assertFalse(plain[0].endswith(":ro"), plain)
                self.assertEqual(self.dest_binds(self.binds("--no-host-writes"), str(path)), [])

    def test_a_named_dir_that_is_a_symlinked_allow_list_entry_is_writable(self) -> None:
        """~/.aws may be a link to a directory elsewhere, as several entries are on a machine
        with a big disk. The bind is of the RESOLVED source at the entry's own path, so a
        per-entry test of the name made `--dir ~/.aws` writable at the resolved path and
        read-only at the path the caller named and the box uses."""
        store = self.root / "aws-store"
        store.mkdir()
        (self.home / ".aws").symlink_to(store)
        got = self.binds("--no-host-writes", "--dir", f"{self.home}/.aws")
        for destination in (f"{self.home}/.aws", str(store)):
            bound = self.dest_binds(got, destination)
            if bound:
                self.assertFalse(any(b.endswith(":ro") for b in bound), f"{destination}: {bound}")
        self.assertTrue(self.dest_binds(got, f"{self.home}/.aws") or self.dest_binds(got, str(store)),
                        f"the named path must be bound somewhere: {got}")

    def test_a_named_dir_above_an_allow_list_entry_is_writable_with_it(self) -> None:
        """`--dir ~/.cache` is one host path by name, and ~/.cache/omp is an allow-list entry
        nested in it. A per-entry test of the name left that nested bind read-only on top of
        the writable one, so the box could write the directory except where it works."""
        (self.home / ".cache").mkdir(exist_ok=True)
        binds = self.binds("--no-host-writes", "--dir", f"{self.home}/.cache")
        for destination in (f"{self.home}/.cache", f"{self.home}/.cache/omp"):
            got = self.dest_binds(binds, destination)
            self.assertTrue(got, f"{destination} is bound: {binds}")
            self.assertFalse(any(b.endswith(":ro") for b in got), f"{destination}: {got}")

    def test_a_named_dir_under_the_grading_farms_root_is_writable(self) -> None:
        """box_dir_bound_why answered "every box has the grading farm's root" for a path under
        it, so no bind of its own was made; under the flag the parent's bind is read-only, and
        `--dir <farm root>/<run>` was silently read-only with nothing said."""
        farm = self.root / "grade-farm"
        (farm / "run1").mkdir(parents=True)
        self.env["AGENTBOX_FARM_ROOT"] = str(farm)
        plain = self.dest_binds(self.binds("--dir", f"{farm}/run1"), f"{farm}/run1")
        self.assertEqual(plain, [], "by default the farm root is bound read-write and covers it")
        got = self.dest_binds(self.binds("--no-host-writes", "--dir", f"{farm}/run1"), f"{farm}/run1")
        self.assertEqual(len(got), 1, f"--dir under the farm root must be bound: {got}")
        self.assertFalse(got[0].endswith(":ro"), got)
        farm_root = self.dest_binds(self.binds("--no-host-writes"), str(farm))
        self.assertTrue(farm_root and all(b.endswith(":ro") for b in farm_root), farm_root)

    def test_a_dir_holding_the_boxs_own_home_is_refused(self) -> None:
        """`--dir $HOME` was refused by name, and nothing refused a directory ABOVE it: /home,
        or a home on a disk root. Such a bind mounts the host's home over the box's own, so its
        private home, its allow-list binds and its session store are the host's."""
        home = self.home / "u"
        home.mkdir()
        script = (f'source "{AGENTBOX}"\nHOME="{home}"\n'
                  f'add_box_dir "{self.home}"\n')
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                env={**self.env, "HOME": str(home)}, check=False, timeout=120)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("would shadow the box's own home", result.stderr)
        taken = subprocess.run(["bash", "-c", f'source "{AGENTBOX}"\nHOME="{home}"\n'
                                              f'add_box_dir "{self.work}" && echo TAKEN'],
                               capture_output=True, text=True,
                               env={**self.env, "HOME": str(home)}, check=False, timeout=120)
        self.assertIn("TAKEN", taken.stdout, taken.stderr)


if __name__ == "__main__":
    unittest.main()
