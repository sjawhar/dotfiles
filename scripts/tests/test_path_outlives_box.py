#!/usr/bin/env python3
"""path-outlives-box: a write's survival is read from the mount, never from the path.

The bug this guards against is not a crash: it is a confident wrong answer. On 2026-11-08
two lanes lost work kept at /mnt/nvme/... because that path is a host bind in a box that was
given a --dir for it and the box's own overlay in every other box, at the same moment, on the
same machine. A checker that decides from the path string is wrong for half the fleet, so each
case below drives the tool through a stub findmnt and asserts the verdict AND the exit status.
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "path-outlives-box"


def run(findmnt_output, args, extra_env=None, workspace_mount="", storage_mount=""):
    """Return separate findmnt fixtures for the exact workspace mount and the requested path."""
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "findmnt"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            'case " $* " in\n'
            '*" -M $AGENTBOX_PRIVATE_STORAGE ") printf "%s\\n" "$FINDMNT_STORAGE" ;;\n'
            '*" -M "*) printf "%s\\n" "$FINDMNT_WORKSPACE" ;;\n'
            '*) printf "%s\\n" "$FINDMNT_OUT" ;; esac\n'
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ)
        env["PATH"] = f"{d}:{env['PATH']}"
        env["FINDMNT_OUT"] = findmnt_output
        env["FINDMNT_WORKSPACE"] = workspace_mount
        env["FINDMNT_STORAGE"] = storage_mount
        env.pop("AGENTBOX_BOX", None)
        env.pop("AGENTBOX_WORKSPACE", None)
        env.pop("AGENTBOX_BOXES", None)
        env.pop("AGENTBOX_PRIVATE_STORAGE", None)
        env.update(extra_env or {})
        p = subprocess.run([str(TOOL)] + args, capture_output=True, text=True, env=env)
        return p


class PathOutlivesBox(unittest.TestCase):
    def test_host_disk_passes(self):
        """A real block device outlives the box: HOST, exit 0."""
        p = run("/dev/nvme47n1[/sami] xfs /mnt/durable/sami", ["/mnt/durable/sami/keep"])
        self.assertIn("HOST", p.stdout)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_overlay_is_box_private(self):
        """The case that cost two lanes their work: overlay means the write dies."""
        p = run("overlay overlay /", ["/mnt/nvme/sami/holdout"])
        self.assertTrue(p.stdout.startswith("EPHEMERAL"), p.stdout)
        self.assertIn("container", p.stdout)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_same_path_both_ways(self):
        """THE discriminating test: one path, two boxes, two answers.

        /mnt/nvme/sami/tmp was /dev/nvme46n1[/sami/tmp] xfs in agentbox-57869c9c891d and
        overlay in agentbox-ecdd9de2d619 at 15:49Z on 2026-11-08. A path-based checker
        cannot produce both, so this is what fails without reading the mount.
        """
        path = "/mnt/nvme/sami/tmp"
        bound = run("/dev/nvme46n1[/sami/tmp] xfs /mnt/nvme/sami/tmp", [path])
        private = run("overlay overlay /", [path])
        self.assertIn("HOST", bound.stdout)
        self.assertEqual(bound.returncode, 0)
        self.assertTrue(private.stdout.startswith("EPHEMERAL"), private.stdout)
        self.assertEqual(private.returncode, 1)

    def test_local_ssd_is_not_safe(self):
        """A real device that is nonetheless empty after a machine stop must not read as safe."""
        p = run("/dev/md0 xfs /mnt/scratch", ["/mnt/scratch/sami/build"])
        self.assertIn("EPHEMERAL", p.stdout)
        self.assertIn("machine stop", p.stdout)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_home_work_and_scratch_binds_of_this_box_disk_are_private(self):
        env = {"AGENTBOX_BOX": "agentbox-example", "AGENTBOX_WORKSPACE": "/boxes/agentbox-example"}
        for target, root in (("/home/sami", "/home"), ("/work", "/work"), ("/mnt/scratch/sami", "/scratch")):
            with self.subTest(target=target):
                p = run(f"/dev/loop23[{root}] ext4 {target} 7:23 {root}", [target],
                        extra_env=env, workspace_mount="/dev/loop23 ext4 /boxes/agentbox-example 7:23 /")
                self.assertTrue(p.stdout.startswith("BOX"), p.stdout)
                self.assertIn("agentbox-example", p.stdout)
                self.assertEqual(p.returncode, 1)

    def test_a_host_bind_on_the_same_filesystem_as_an_unlimited_box_is_not_box_private(self):
        env = {"AGENTBOX_BOX": "agentbox-example", "AGENTBOX_WORKSPACE": "/boxes/agentbox-example"}
        workspace = "/dev/nvme0[/boxes/agentbox-example] xfs /boxes/agentbox-example 259:1 /boxes/agentbox-example"
        host = run("/dev/nvme0[/src] xfs /home/sami/src 259:1 /src", ["/home/sami/src"],
                   extra_env=env, workspace_mount=workspace)
        private = run("/dev/nvme0[/boxes/agentbox-example/work] xfs /work 259:1 /boxes/agentbox-example/work",
                      ["/work"], extra_env=env, workspace_mount=workspace)
        self.assertTrue(host.stdout.startswith("HOST"), host.stdout)
        self.assertEqual(host.returncode, 0)
        self.assertTrue(private.stdout.startswith("BOX"), private.stdout)
        self.assertEqual(private.returncode, 1)

    def test_unlimited_scratch_on_the_images_disk_still_dies_with_the_box(self):
        target = "/boxes/agentbox-example/.agentbox-storage"
        env = {"AGENTBOX_BOX": "agentbox-example", "AGENTBOX_WORKSPACE": "/boxes/agentbox-example",
               "AGENTBOX_PRIVATE_STORAGE": target}
        p = run("/dev/md0[/disks/agentbox-example.storage/scratch] xfs /mnt/scratch/sami 9:0 /disks/agentbox-example.storage/scratch",
                ["/mnt/scratch/sami"], extra_env=env,
                workspace_mount="/dev/nvme0[/boxes/agentbox-example] xfs /boxes/agentbox-example 259:1 /boxes/agentbox-example",
                storage_mount=f"/dev/md0[/disks/agentbox-example.storage] xfs {target} 9:0 /disks/agentbox-example.storage")
        self.assertTrue(p.stdout.startswith("BOX"), p.stdout)
        self.assertEqual(p.returncode, 1)

    def test_tmpfs_is_memory(self):
        p = run("tmpfs tmpfs /dev/shm", ["/dev/shm/x"])
        self.assertIn("MEMORY", p.stdout)
        self.assertEqual(p.returncode, 1)

    def test_names_the_box_it_dies_with(self):
        """'Dies with the box' is useless without saying which box."""
        p = run("overlay overlay /", ["/mnt/nvme/sami/x"],
                extra_env={"AGENTBOX_BOX": "agentbox-ecdd9de2d619"})
        self.assertIn("agentbox-ecdd9de2d619", p.stdout)

    def test_unresolvable_path_is_not_silently_safe(self):
        """findmnt printing nothing must never read as HOST."""
        p = run("", ["/no/such/path"])
        self.assertIn("UNKNOWN", p.stdout)
        self.assertNotIn("HOST", p.stdout)
        self.assertEqual(p.returncode, 1)

    def test_exit_is_worst_case_over_several_paths(self):
        """A handoff writer gates on the exit status, so one bad path must fail the run."""
        p = run("overlay overlay /", ["/a", "/b"])
        self.assertEqual(p.returncode, 1)

    def test_no_paths_is_usage_error(self):
        p = run("overlay overlay /", [])
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2) if "-v" in sys.argv else unittest.main()
