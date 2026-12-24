#!/usr/bin/env python3
"""Host caches, disk defaults, admission and online growth for agent boxes."""
import os
import pwd
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "agentbox"


class BoxStorage(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = {**os.environ, "AGENTBOX_IDENTITY_FILE": str(self.root / "not-a-box"),
                    "AGENTBOX_BOX": "", "AGENTBOX_HOST": "sami-devbox",
                    "AGENTBOX_BOXES": str(self.root / "boxes"),
                    "AGENTBOX_DISKS": str(self.root / "disks"),
                    "AGENTBOX_CACHE_ROOT": str(self.root / "box-cache"),
                    # The script sources $DOTFILES_DIR/agent-secrets/broker-url.sh: this tree's, not $HOME/.dotfiles's.
                    "DOTFILES_DIR": str(SCRIPT.parents[1])}
        self.env.pop("AGENTBOX_DISK", None)

    def run_shell(self, body, **env):
        return subprocess.run(["bash", "-c", f"source {shlex.quote(str(SCRIPT))}\n{body}"],
                              env={**self.env, **env}, text=True, capture_output=True, timeout=30)

    def test_disk_default_depends_on_physical_host(self):
        for host, size in (("sami-devbox", "128g"), ("sami-rocqperf", "32g"), ("laptop", "32g")):
            with self.subTest(host=host):
                result = self.run_shell('echo "$BOX_DISK"', AGENTBOX_HOST=host)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), size)

    def test_environment_keeps_build_caches_and_temp_on_the_box_disk(self):
        config = self.root / "config" / "agent-session"
        config.mkdir(parents=True)
        (config / "env").write_text(
            "export TMPDIR=/mnt/nvme/host/session-tmp/old GOTMPDIR=/mnt/nvme/host/gotmp\n"
            "export GOCACHE=/mnt/scratch/host/gocache GOMODCACHE=/mnt/nvme/host/gomodcache\n"
            "export OTHER_SETTING=kept\n"
        )
        (config / "env").chmod(0o600)
        result = self.run_shell(
            'NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; session_env agentbox-cachetest',
            XDG_CONFIG_HOME=str(config.parent),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        args = result.stdout.splitlines()
        cache = Path("/mnt/scratch") / pwd.getpwuid(os.getuid()).pw_name / "cache"
        for key, suffix in (("AGENTBOX_CACHE", ""), ("XDG_CACHE_HOME", ""), ("GOCACHE", "go-build"),
                            ("GOMODCACHE", "go-mod"), ("npm_config_cache", "npm"),
                            ("BUN_INSTALL_CACHE_DIR", "bun"), ("UV_CACHE_DIR", "uv"),
                            ("PIP_CACHE_DIR", "pip")):
            self.assertEqual([arg for arg in args if arg.startswith(f"{key}=")], [f"{key}={cache / suffix}"])
        for key in ("TMPDIR", "GOTMPDIR"):
            self.assertEqual([arg for arg in args if arg.startswith(f"{key}=")], [f"{key}=/tmp"])
        self.assertIn("OTHER_SETTING=kept", args)
        self.assertIn("AGENTBOX_SESSION_ENV_LOADED=1", args)
        self.assertFalse(any(x.startswith("CARGO_TARGET_DIR=") for x in args))

    def test_environment_takes_the_images_tools_and_none_of_the_host_mise_store(self):
        result = self.run_shell('NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; session_env agentbox-pathtest')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = result.stdout.splitlines()
        path = next(x for x in args if x.startswith("PATH=")).removeprefix("PATH=").split(":")
        dotfiles, home = self.env["DOTFILES_DIR"], self.env["HOME"]
        self.assertEqual(path[0], f"{dotfiles}/shims")
        for image_dir in ("/opt/legion/bin", "/opt/omp/bin", "/opt/codegraph/bin", "/opt/mise/shims"):
            self.assertIn(image_dir, path)
        # The image's copies of the dotfiles shims (/opt/sami/bin) and the host's own tools only fill
        # gaps: shims/secrets would take an image copy ahead of mise's shims as its real binary.
        self.assertEqual(path[path.index("/bin") + 1:], ["/opt/sami/bin", f"{home}/.local/bin", f"{home}/.pulumi/bin"])
        self.assertFalse([d for d in path if "mise" in d and not d.startswith("/opt/")], path)
        self.assertFalse([d for d in path if d.endswith("/.dotfiles/bin") or d == f"{dotfiles}/bin"], path)
        # mise's variables are the image's: the launcher sets none of them.
        self.assertFalse([x for x in args if x.startswith("MISE_")], args)
        # A bare name: docker removes the image's OMP_PROFILE (legion) when it has none of its own.
        self.assertEqual(args[args.index("OMP_PROFILE") - 1], "-e")

    def test_environment_names_the_boxs_own_directory_for_mise_to_trust(self):
        """The entrypoint adds AGENTBOX_WORKSPACE to mise's trusted paths: the box's own directory,
        which holds its clones, and not a directory above it."""
        result = self.run_shell('NETWORK_GATEWAY=172.31.0.1; forward_channels() { :; }; loopback_services() { :; }; session_env agentbox-trusttest')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = result.stdout.splitlines()
        workspace = [x for x in args if x.startswith("AGENTBOX_WORKSPACE=")]
        self.assertEqual(workspace, [f"AGENTBOX_WORKSPACE={self.root / 'boxes/agentbox-trusttest'}"])
        self.assertEqual(args[args.index(workspace[0]) - 1], "-e")

    def test_the_checkout_defaults_to_the_one_this_script_is_in(self):
        """The pod image runs the launcher through /opt/sami/bin/agentbox, a link into its checkout,
        with no DOTFILES_DIR and no ~/.dotfiles: $HOME/.dotfiles as the default made it die sourcing
        agent-secrets/broker-url.sh. A copy of the script that `new` re-execs gets the same checkout."""
        link_dir = self.root / "bin"
        link_dir.mkdir()
        (link_dir / "agentbox").symlink_to(SCRIPT)
        home = self.root / "home"
        home.mkdir()
        env = {k: v for k, v in self.env.items() if k != "DOTFILES_DIR"} | {"HOME": str(home)}
        result = subprocess.run(
            ["bash", "-c", f'source {shlex.quote(str(link_dir / "agentbox"))}\nbash -c \'printf "%s\\n" "$DOTFILES_DIR"\''],
            env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(SCRIPT.parents[1]))
        usage = subprocess.run([str(link_dir / "agentbox")], env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(usage.returncode, 2, usage.stderr)
        self.assertIn("agentbox new", usage.stderr)
        # A caller's checkout is kept as the caller spelled it, a link to the tree here.
        tree = self.root / "dotfiles-link"
        tree.symlink_to(SCRIPT.parents[1])
        kept = self.run_shell('printf "%s\\n" "$DOTFILES_DIR"', DOTFILES_DIR=str(tree), HOME=str(home))
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(kept.stdout.strip(), str(tree))

    def test_cargo_cache_mounts_come_from_the_box_disk(self):
        result = self.run_shell('BOX_DISK_BYTES=1; box_cache_mounts agentbox-cachetest')
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.root / "boxes/agentbox-cachetest/.agentbox-storage/scratch/cache"
        for child in ("go-build", "go-mod", "npm", "bun", "uv", "pip", "cargo-registry", "cargo-git"):
            self.assertTrue((cache / child).is_dir(), child)
        self.assertEqual(result.stdout.splitlines(), [
            "-v", f"{cache}/cargo-registry:/opt/mise/cargo/registry",
            "-v", f"{cache}/cargo-git:/opt/mise/cargo/git",
        ])

    def test_closed_box_removes_only_its_own_host_cache(self):
        first = self.root / "box-cache/agentbox-one"
        second = self.root / "box-cache/agentbox-two"
        first.mkdir(parents=True)
        second.mkdir()
        (first / "cache").write_text("build output")
        result = self.run_shell('docker() { return 0; }; close_box_cache agentbox-one')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(first.exists())
        self.assertTrue(second.is_dir())

    def test_cache_is_kept_until_container_removal_is_confirmed(self):
        """A container that still exists, or a docker that cannot say, leaves the cache in place:
        a failed removal, said with the command that completes it, and status 1."""
        cache = self.root / "box-cache/agentbox-one"
        cache.mkdir(parents=True)
        for docker in ('docker() { echo agentbox-one; };', 'docker() { return 1; };'):
            result = self.run_shell(docker + ' close_box_cache agentbox-one')
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertTrue(cache.is_dir())
            self.assertIn(f"removing agentbox-one's cache {cache} failed", result.stderr)
            self.assertIn(f"rm -rf {cache}", result.stderr)
            self.assertNotIn("kept", result.stderr)

    def test_an_unlimited_box_storage_directory_is_collected_and_removed_on_close(self):
        first = "agentbox-000000000001"
        second = "agentbox-000000000002"
        for box in (first, second):
            (self.root / "disks" / f"{box}.storage" / "work").mkdir(parents=True)
        result = self.run_shell(
            f'docker() {{ :; }}; systemctl() {{ :; }}; mountpoint() {{ return 1; }}; '
            f'collect_candidates; close_box_dir {first}',
            AGENTBOX_RUN_BASE=str(self.root / "run"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [first, second])
        self.assertFalse((self.root / "disks" / f"{first}.storage").exists())
        self.assertTrue((self.root / "disks" / f"{second}.storage" / "work").is_dir())


    def test_failed_cache_creation_never_emits_a_bind_for_docker_to_create(self):
        scratch = self.root / "boxes" / "agentbox-cachetest" / ".agentbox-storage" / "scratch"
        scratch.mkdir(parents=True)
        (scratch / "cache").write_text("not a directory")
        result = self.run_shell('BOX_DISK_BYTES=1; out="$(box_cache_mounts agentbox-cachetest)" || exit 7; printf "%s" "$out"')
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_admission_refuses_under_500_gib_and_accepts_the_boundary(self):
        for free, allowed in ((500 * 1024**3 - 1, False), (500 * 1024**3, True)):
            result = self.run_shell(f'df() {{ printf "Avail\\n{free}\\n"; }}; check_box_disk_space')
            self.assertEqual(result.returncode == 0, allowed, result.stderr)
            if not allowed:
                self.assertIn("500 GiB", result.stderr)
                self.assertIn(str(self.root), result.stderr)

    def test_every_image_creation_path_checks_host_space_before_creating_state(self):
        result = self.run_shell('df() { printf "Avail\\n535797170176\\n"; }; truncate() { echo unexpected-truncate; exit 99; }; set_disk_bytes; open_box_disk agentbox-denied')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("500 GiB", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "boxes").exists())

    def test_growth_refreshes_loop_then_resizes_and_refuses_shrink(self):
        disks = self.root / "disks"
        disks.mkdir()
        image = disks / "agentbox-test.img"
        with image.open("wb") as handle:
            handle.truncate(1024**3)
        body = '''
resolve_box() { echo agentbox-test; }
mountpoint() { return 0; }
findmnt() { echo /dev/loop123; }
sudo() {
    shift
    if [[ "$1" == losetup && "$2" == -j ]]; then echo /dev/loop123
    else printf '%s\\n' "$*"; fi
}
cmd_grow agentbox-test 2g
'''
        result = self.run_shell(body)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(image.stat().st_size, 2 * 1024**3)
        self.assertLess(result.stdout.index("losetup -c /dev/loop123"), result.stdout.index("resize2fs /dev/loop123"))
        result = self.run_shell(body.replace("2g", "1g"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(image.stat().st_size, 2 * 1024**3)
        self.assertIn("shrink", result.stderr)


if __name__ == "__main__":
    unittest.main()
