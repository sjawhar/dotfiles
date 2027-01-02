# sami-devbox: provision and drill (dispatch://INFRA-993, cutover step 2)

sami-devbox is the Google Cloud VM that replaces sami-rocqperf
and sami-leanperf. agent-infra declares it (`bootstrap/samidevbox.go`) and its outside responder
(`monitoring/responder.go`); these files make it a machine a session can move to, and prove it.
Step 2 runs with no session on the machine. It never copies session data (step 3) and never
moves a session (step 5).

| File | Runs where | What |
| --- | --- | --- |
| `devbox/gce-disks`, `gce-disks.service`, `gce-disks-ready.conf`, `gce-disks-ready.target`, `gce-disks-trash.service` | sami-devbox, root, every boot | the disks and their binds, the units that wait for them, and the deletion of the old scratch `/tmp` after a boot (`devbox/gce-disks`' header; each unit's comment; "The boot disk holds the OS only" below) |
| `devbox/gce-host.sh` | sami-devbox, sudo, once | the root layer (its header lists each part) |
| `devbox/sami-devbox-provision` | sami-rocqperf, or sami-devbox itself (its header says which steps) | the whole provisioning run, step by step (its header lists the steps) |
| `devbox/sami-devbox-model-routes` | sami-devbox, by `sami-devbox-provision` step install | the gateway's Flex tiers in omp's models; no OpenAI route in the box's omp overlay, so `omp/config.yml`'s Codex-then-API-credits order holds; no `google-vertex` provider, which called Vertex AI past the model gateway, with each of its names in `omp/config.local.yml` moved to the same Gemini model of the `google` provider at the gateway (Gemini 3.1 Pro as `gemini-3.1-pro-preview-customtools`) or removed; it prints each entry it changes (its header says why) |
| `devbox/sami-devbox-check` | sami-devbox | A2, and the disks half of A5 (its header lists its modes) |
| `devbox/sami-devbox-drill` | sami-rocqperf | A5 and A6: `restart`, then `silence` |

## Before the run

- agent-infra `bootstrap/` and `monitoring/` applied with sami-devbox in us-west4-a (#1341,
  #1351, #1386): the VM, its disks, the dev-box@ token grant, the CronJob `box-monitor` and the
  monitor `box-monitor-silent-sami-devbox`.
- Sami at hand for the `host` step: the machine joins the tailnet as his own node
  (dispatch://INFRA-1099), so `installers/tailscale.sh` prints a login URL and waits until he
  signs in there as sami@theorem.dev. After the join, bootstrap/'s hosts entries `sami-devbox`
  and `sami-devbox-v6` must hold the two addresses the step prints (agent-infra
  `bootstrap/README.md`, "sami-devbox", "The tailnet").

## The run

```sh
~/.dotfiles/devbox/sami-devbox-provision   # on sami-rocqperf; --from or --only a later step also on sami-devbox
~/.dotfiles/devbox/sami-devbox-drill restart
~/.dotfiles/devbox/sami-devbox-drill silence
```

Two steps need a person, `host` and `broker`; the provisioning script's header says what each asks
of them.

The Google Cloud devbox installer masks `networkd-dispatcher.service` so container and sandbox
link changes do not spawn `networkctl`. On sami-devbox, the `carrier`, `degraded`, `dormant`,
`no-carrier`, `off`, and `routable` hook directories under `/etc/networkd-dispatcher` are empty.
Under `/usr/lib/networkd-dispatcher`, only `off.d` and `routable.d` contain a hook:
`20-chrony-onoffline`, linked to `/usr/lib/NetworkManager/dispatcher.d/20-chrony-onoffline`.
It runs `chronyc onoffline` on those transitions. Chrony can keep its sources online on this
VM because its network interface and time source stay reachable.

In 90-second traces on sami-devbox, 18 `networkctl` runs acquired the kernel's routing netlink
lock (`rtnl`) 8,387 times and spent 1.13 seconds waiting for it before the mask. After the mask,
`networkctl` acquired it zero times. Bazel sandboxes and network namespace cleanup still held
the lock for the longest periods.

`systemctl is-enabled networkd-dispatcher` should print `masked`. To undo, run
`sudo systemctl unmask networkd-dispatcher.service`. Use a separate
`sudo systemctl start networkd-dispatcher.service` to start it immediately. The combined
`sudo systemctl unmask --now networkd-dispatcher.service` behaves differently across systemd
versions. The next devbox install applies the mask again.

The drill's `silence` suspends the CronJob itself (its header says what it proves and how):
dev-sjawhar@ may get and patch `cronjobs/box-monitor` in namespace `box-monitor` and nothing else
there (agent-infra cluster-grants, theorem-labs/agent-infra#1418). Check it with the plain form,
`kubectl auth can-i patch cronjobs/box-monitor -n box-monitor`; the `cronjobs.batch/<name>` form
answers yes for any name. Run it as
`sami-devbox-drill silence --handle @slack-Theorem-fleet-alerts`. The drill runs as the box's
account, so it stops working once the box's clients act as dev-box@theorem-agent-infra
(`installers/agent-identity.sh`), which holds no patch on `cronjobs/box-monitor`.

`/etc/modprobe.d/devbox-no-nfs.conf` blocks the unused Network File System (NFS) client modules so
sandbox network namespaces do not wake udev workers through NFS events; to undo it, delete the file
and run `sudo modprobe nfs`.

## The account its clients act as

The VM runs as `dev-sjawhar@theorem-agent-infra` until its account changes, which Google allows
only while the VM is stopped. The metadata relay lets every client act as
`dev-box@theorem-agent-infra` before that, with no stop (`installers/agent-identity.sh`'s header
says how).

- The switch: `bash ~/.dotfiles/installers/agent-identity.sh dev-box@theorem-agent-infra.iam.gserviceaccount.com`.
  Its header says what it changes and when it refuses. Each running unit, shell and session keeps
  its old environment until it restarts.
- The revert: the same command with `dev-sjawhar@theorem-agent-infra.iam.gserviceaccount.com`.

## The secret files (step 2's copy)

`sami-devbox-provision`'s `SECRET_FILES` lists them, each with why, and its header says how step
secrets copies them. No person's login is among them: the Google, Azure and
GitHub sign-ins of the spec's exclusion list stay on sami-rocqperf, and so does `~/.config/gcloud`
as a whole (its `credentials.db` holds Sami's refresh token).

omp's `~/.omp/agent/agent.db` here holds one person's login on purpose: Sami's own login, added by
him 22:40Z while fixing the stall (2026-11-03, provider `anthropic`, sami@theorem.dev). A2's login
check (`host_omp_logins` in `sami-devbox-check`) accepts exactly that row as a note; any other
person's row is a FAIL.

`.dotfiles/secrets.env` is the one of them git tracks, and its copy differs from its commit on
purpose. `scripts/dotfiles-follow`, when it runs here (nothing arms it on this machine; see
`devbox/install.sh`),
keeps every `SECRET_FILES` path that git tracks (read from this list, not a second one) and
refuses on any other change; it also refuses when main changes such a file
(`scripts/dotfiles-follow.md`).

## A2

`devbox/sami-devbox-check`'s header says what A2 asks and lists the script's modes; each line it
prints says what was expected and what was read.

## A5 and A6 (the drill)

`devbox/sami-devbox-drill`'s header says what each subcommand checks and what passes.

## The boot disk holds the OS only

The boot disk holds the OS and nothing that grows with work (spec "Shape and disks";
sami-rocqperf's root filled up). `devbox/gce-disks` makes each bind below at every boot. A2's
"root disk" line (`sami-devbox-check --root`) FAILs when
something grows on `/` again.

| Path | Bound from | In effect |
| --- | --- | --- |
| `/home` | `/mnt/nvme/home` | since provisioning |
| `/var/lib/docker`, `/var/lib/containerd`, `/var/lib/sysbox` | `/mnt/nvme/<name>` | since provisioning |
| `/theorem`, `/theorem-ext4`, `/theorem-xfs` | `/mnt/nvme/<name>` | since 2026-11-03 17:21Z |
| `/tmp`, `/var/tmp` | `/mnt/scratch/tmp`, `/mnt/scratch/var-tmp` (mode 1777) | from the next planned reset |

`devbox/journald-cap.conf` and `devbox/logrotate-rsyslog`, which `devbox/gce-host.sh` installs,
bound what journald and rsyslog keep on `/`.

### The lane paths

On 2026-11-03 12:16-12:23Z a lane's move from sami-leanperf wrote 10 GiB of build logs into
`/theorem` and `/theorem-xfs` on the boot disk. At 17:18-17:21Z they moved to the state disk under
`cgroup-guard.sh`: a file only on the boot disk was copied; a file on both disks with other bytes
kept the lane's newer copy at its path and the bulk copy's beside it as `<file>.leanperf-copy`.
Then the binds were made on the live system. The lane had agreed, and had stopped its writer.

An agent box binds its `--dir` paths when it starts, so a bind made later on the host does not
reach a running box: its writes still go to the boot-disk directory under the bind. A session
that writes there stops its writers, waits for the host bind, and starts a new box with
`agentbox move --self`. The boot-disk directory under a bind must then be emptied before the next
boot: at boot `gce-disks` refuses to bind over a target that holds data when the state disk's
copy holds data too, and the machine is then not ready.

### /tmp and /var/tmp

`gce-disks` binds `/tmp` and `/var/tmp` only while the machine boots, before
`multi-user.target`, and never over a live `/tmp`: that would hide every file, socket and lock
the running sessions hold there. So the bind takes effect at the next planned reset, one where
every resident session is at a safe point and synced, as on the morning of 2026-11-03. Until then
A2 shows a WAIT line for each, and a
`systemctl restart gce-disks` (gce-host.sh runs one) leaves them as they are and says so.

At that boot:

- `systemd-tmpfiles-setup` empties the boot disk's `/tmp`, as at every boot now. What a session
  keeps in `/tmp` is lost at a reset with or without the bind: before the reset, copy what must
  stay to `/mnt/nvme/<user>/`.
- `gce-disks` prepares the scratch copies and binds both (the comment above `bind_tmp` in
  `devbox/gce-disks` says how); `/var/tmp` keeps its files across the reset as before. What it
  clears from the scratch copies it moves to `/mnt/scratch/.gce-disks-trash`, and
  `gce-disks-trash.service` deletes that after the boot.
- A stop of the VM empties both, with the rest of `/mnt/scratch`.

### The local-SSD scratch

A stop of the VM erases every local SSD, so the next start needs a fresh `scratch` RAID 0 and XFS.
A reboot preserves them.

- Inactive array (`scratch_array`): `disk_type` probes every SSD before `mdadm` creates or assembles the array.
  Creation requires no signature on any SSD. Assembly requires every SSD to be a RAID member with
  the same UUID from `mdadm --examine`.
  Other SSD signatures, unreadable RAID superblocks, missing or different UUIDs, and mixtures of
  blank SSDs and RAID members stop before `mdadm --create` or `mdadm --assemble`.
- Already-active array (`scratch_array`): the SSD holders must name one array, and its member count
  must match the SSD count. This path returns that array without probing individual SSDs or running
  `mdadm --examine`.
- Array filesystem (`mount_scratch`): `disk_type` probes the array even when it was already active.
  It keeps existing XFS and makes XFS only when the probe finds no signature on the array.
  Other array signatures or probe failures stop before `mkfs.xfs` or `ensure_mount`,
  possibly after `mdadm --assemble`.

At either probe stage, a partition table, a bad superblock checksum or conflicting signatures causes refusal.
A device of no size or a failed probe also causes refusal. The unit is then red and the machine is not ready.
`gce-disks` never formats, clears or rebuilds a refused disk itself. Read the disk before doing anything to it.

## Next planned reset

What takes effect only at the next planned reset, and what to do after it:

- `/tmp` and `/var/tmp` are bound from `/mnt/scratch` (above); A2's two scratch WAIT lines become
  ok lines.
- tailscaled restarts with the nofile drop-in (`devbox/nofile.conf`, installed by gce-host.sh as
  `/etc/systemd/system/tailscaled.service.d/60-nofile.conf`). Then remove MoveShepherd's
  `ulimit -n 65536` line at the top of sami-devbox's `~/.bashrc` (keep the backup
  `~/.bashrc.bak-20261103T1900Z`), and show that a fresh ssh gets `ulimit -Sn` = 65536. While the
  line is there no ssh check can show the drop-in's effect: the session's `bash -c` sources
  `~/.bashrc` (SSH_CLIENT is set) before it runs the command, so it reads 65536 either way (seen
  2026-11-03). So remove the line first, then check, and put it back if the check fails:

  ```sh
  # from another machine, after the reset (or after `sudo systemctl restart tailscaled`):
  ssh sami@sami-devbox 'systemctl show tailscaled -p LimitNOFILESoft -p ExecMainStartTimestamp'  # 65536, after the drop-in
  ssh sami@sami-devbox "sed -i '/^# MoveShepherd 2026-11-03: git receive-pack/d; /^ulimit -n 65536 2>\/dev\/null\$/d' ~/.bashrc"
  ssh sami@sami-devbox 'ulimit -Sn; bash --norc --noprofile -c "ulimit -Sn"'  # must print 65536 twice
  # if not: put the two lines back at the top of ~/.bashrc from ~/.bashrc.bak-20261103T1900Z
  ```

  A2's tailscaled nofile line then reads ok instead of WAIT.

## Starting a session

Every session on sami-devbox runs in an agent box (spec R2). Run each line on sami-devbox, or after
`ssh sami@sami-devbox` from another machine:

```sh
agent-new --repo <repo> --name <N> @<brief>   # start: worktree ~/src/<repo>-<N>, a box, tmux window agents:<N>
tmux capture-pane -p -t agents:<N>; agentbox ls; envoy ps | grep '<repo>-<N>'   # see
tmux kill-window -t agents:<N>; agent-workspace rm ~/src/<repo>-<N>   # stop: the box closes, its knives claims go; then the tree
```

The worktree is a host directory, so it keeps its work after the box closes.

## CodeGraph bases (dispatch://INFRA-6812)

Host sessions start the CodeGraph index of a listed repository (cybermonklabs/legion,
theorem-labs/agent-infra) from a base built on the build cluster, not from a full build. Agent boxes
do not (spec R31): they keep a full index for each checkout.

- `installers/codegraph-base.sh` (run by `devbox/install.sh`) copies the `/opt/codegraph` of the
  legion-worker image in its `LEGION_WORKER_IMAGE` line to
  `~/.local/share/codegraph-base/<digest>/`, and points `current` at it. While that line is empty, it
  installs nothing. To move the pin, change that one line and run the installer on the box. To try a
  candidate first, run it with `CODEGRAPH_BASE_INSTALL_IMAGE=<legion-worker digest>`; that trial
  stays current until a run with a pin moves `current`.
- `shims/codegraph` runs the launcher of the digest `current` names, with the store of bases in
  `~/.cache/codegraph-shared`, on the same disk as `~/src`. Both paths are under HOME whatever
  `XDG_DATA_HOME` or `XDG_CACHE_HOME` say. In a box it runs the image's codegraph, and
  `agentbox/Dockerfile` removes codegraph-base from the box image.
- Rollback: set the earlier digest and run the installer again. To use the codegraph on PATH again,
  remove `~/.local/share/codegraph-base/current`.

## The grading farm (retired)

theorem-labs/grading-tools#1926 (2026-11-14, BET-983) removed `grade-farm/` with the grading boxes:
a grade now runs as a Kubernetes Job on the build cluster. So `devbox/install.sh` no longer installs
`farm`; a fresh clone of grading-tools has no `grade-farm/` to install from. This host still holds
the farm's state: `/mnt/nvme/sami/farm-pkg` (the old clone, venv and shim that `~/.local/bin/farm`
links to), the farm root `/mnt/nvme/sami/grade-farm` and `~/.config/grade-farm`. `scripts/agentbox`
binds those paths into a box while they exist. Removing them is a separate decision.

## Step 3: bulk copy (retired)

The bulk copy of the two old hosts' trees to this host finished in November 2026, and both old
hosts were deleted that month. Its scripts in `devbox/bulk-copy/`, their test and this section's
steps were removed, with the provisioner's step `speed`, which measured the copy's path (Tailscale SSH
from sami-rocqperf to this host). They stay in Git history at commit `78bbc595`. Its relay bucket is being
deleted: nothing may read or write it.

## Known issues

**A box close can wait many minutes in `umount`.** Seen 2026-11-02 from 19:40Z: after a box
exited, its launcher's `sudo umount <boxes>/<box>` stayed in D state for over 15 minutes
(kernel 7.0.0-1014-gcp; stack `cgroup_writeback_umount` → `__flush_workqueue`; dmesg `task
umount:… blocked for more than 368 seconds`). Two kworkers held the CPU in
`cleanup_offline_cgwbs_workfn` / `inode_prepare_wbs_switch` and in `inode_switch_wbs_work_fn` on
a spin lock: the kernel moves every inode a dead cgroup wrote to its parent's writeback, and each
umount on the machine waits for that one global queue (upstream:
<https://lkml.iu.edu/2605.2/01175.html>). The container, its broker key and its knives claims are
already released by then (`close_box` order); only the box's disk image and tree wait. The likely
trigger is millions of files written by a process whose cgroup then ended (a bulk-copy extract,
an ssh session's scope). Mitigation: run every long writer in a persistent systemd unit, so its
cgroup stays alive and its inodes never need moving.
