# sami-devbox: provision and drill (dispatch://INFRA-993, cutover step 2)

sami-devbox is the Google Cloud VM that replaces sami-rocqperf
and sami-leanperf. agent-infra declares it (`bootstrap/samidevbox.go`) and its outside responder
(`monitoring/responder.go`); these files make it a machine a session can move to, and prove it.
Step 2 runs with no session on the machine. It never copies session data (step 3) and never
moves a session (step 5).

| File | Runs where | What |
| --- | --- | --- |
| `devbox/gce-disks`, `gce-disks.service`, `gce-disks-ready.conf` | sami-devbox, root, every boot | the disks and their binds (`devbox/gce-disks`' header; "The boot disk holds the OS only" below) |
| `devbox/gce-host.sh` | sami-devbox, sudo, once | the root layer (its header lists each part) |
| `devbox/sami-devbox-provision` | sami-rocqperf, or sami-devbox itself (its header says which steps) | the whole provisioning run, step by step (its header lists the steps) |
| `devbox/sami-devbox-model-routes` | sami-devbox, by `sami-devbox-provision` step install | the gateway's Flex tiers in omp's models, and no OpenAI route in the box's omp overlay, so `omp/config.yml`'s Codex-then-API-credits order holds (its header says why) |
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
  `devbox/gce-disks` says how); `/var/tmp` keeps its files across the reset as before.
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

## After an outage

When every process of uid 1000 dies (a kill(-1): 2026-12-24 at 23:55:55Z and 2026-12-25 at
01:11:52Z), the root unit `user-recover@1000.service` (devbox/user-recover) starts user@1000 again,
keeps /run/user/1000 mounted for the agent boxes, starts the agentbox relays again, starts the
workspace tmux server again (whose .tmux.conf restores the omp panes) and resumes each session that
was live before the outage. It needs no person. Its journal says what it did, and #fleet-alerts gets
one line per outage:

```sh
journalctl -u user-recover@1000 -o cat | tail      # what it did
sudo /usr/local/sbin/user-recover --uid 1000 --status   # what it reads now, and what it would do
sudo systemctl stop user-recover@1000              # turn it off (installers/user-recover.sh then leaves it alone only if also disabled)
```

## The grading farm (retired)

theorem-labs/grading-tools#1926 (2026-11-14, BET-983) removed `grade-farm/` with the grading boxes:
a grade now runs as a Kubernetes Job on the build cluster. So `devbox/install.sh` no longer installs
`farm`; a fresh clone of grading-tools has no `grade-farm/` to install from. This host still holds
the farm's state: `/mnt/nvme/sami/farm-pkg` (the old clone, venv and shim that `~/.local/bin/farm`
links to), the farm root `/mnt/nvme/sami/grade-farm` and `~/.config/grade-farm`. `scripts/agentbox`
binds those paths into a box while they exist. Removing them is a separate decision.

## Step 3's first action

`sami-devbox-provision --only speed` measures ssh over Tailscale from sami-rocqperf to sami-devbox
(one stream and four), the path the bulk copy takes. No host in us-west4 that this work may use
existed before sami-devbox (2026-11-02: the only running us-west4 VM was another person's).

## Step 3: bulk copy

The first pass goes through a GCS relay, `gs://sami-devbox-copy-usw4` (us-west4, Standard,
objects deleted after 7 days). The old box writes tar shards of about 6 GiB; sami-devbox
extracts each one and deletes the object. Later passes are `rsync` over Tailscale, into the
same targets, until a pass copies under 50 GiB.

### Where each tree goes

| From | To |
| --- | --- |
| rocqperf `/mnt/durable` (`sami/` first, then the rest) | `/mnt/durable`, same paths |
| rocqperf `/mnt/nvme/sami` | `/mnt/nvme/sami` |
| rocqperf `/home/sami` | stage: `/mnt/nvme/cutover-stage/sami-rocqperf/home/sami` |
| leanperf `/theorem-ext4`, `/theorem-xfs` (first), `/theorem` | `/mnt/nvme/theorem-ext4`, `/mnt/nvme/theorem-xfs`, `/mnt/nvme/theorem` |
| leanperf `/home/sami` | stage: `/mnt/nvme/cutover-stage/sami-leanperf/home/sami` |

### The stage

A home never extracts over the live `/home/sami`: its gcloud config, its hand-made user units,
its `~/.omp` (global omp state copies only at step 5) and its dotfiles working copy would
replace the new machine's. Each old box has one directory under `/mnt/nvme/cutover-stage/`,
readable by its owners, with a `README.md` that names what is in it and the copy date.

No unit file and no `.wants` link goes into a live `~/.config/systemd/user`. A service moves
at step 4, when its owner moves it, from the stage, and only after the old box's copy is
stopped and disabled.

### The old leanperf paths

Lanes have `/theorem`, `/theorem-ext4` and `/theorem-xfs` in their scripts. `devbox/gce-disks`
binds `/mnt/nvme/<name>` on each at every boot; see "The lane paths" below.

### What the copy leaves out

- Logins: `~/.config/gcloud/{application_default_credentials.json,legacy_credentials,credentialed_accounts.db,credentials.db,access_tokens.db}`, `~/.azure`, `~/.config/gh/hosts.yml`.
- `/mnt/nvme/sami/boxid` (an Azure federation credential; it breaks gcloud on Google; `installers/gcloud-boxid.sh` makes its `gcloud-box` and `infra-kubeconfig` here as the VM's account) and `/mnt/nvme/sami/session-tmp`.
- Caches that installers rebuild: `/mnt/nvme/sami/{gocache,cache,gomodcache,uvcache,git-objects,agentbox,elan}`, `~/.cache`, `~/.mise`.
- rocqperf `/mnt/durable/lost+found` and `/mnt/durable/swapfile-overflow`.

A file that changes during the first pass is fine: the rsync passes bring the deltas. Hard
links between shards arrive as copies; the last rsync pass (`-H`) restores them.

### Load guards

Every process on an old box runs under `nice -n 19 ionice -c3`, but both disks of sami-rocqperf
that the copy reads (`nvme0n2` = `/mnt/durable`, an Azure P50 capped near 7,500 IOPS and
250 MB/s, and the root disk `nvme0n1`) have the `none` scheduler, which ignores the idle class.
So the copy runs only inside two units with cgroup `io.max`: `devbox-copy-up-rocqperf`
(`/mnt/durable`: 500 read IOPS, 25 MB/s) and `devbox-copy-up-rocqperf-nvme` (`/mnt/nvme/sami`
and `/home/sami`: md127 10,000 IOPS; nvme0n1 1,000 IOPS, 50 MB/s). A later job reuses those units
(start it with the same name and caps); no new unit. `monitor.sh`'s header and its floors
(`LOCAL_FLOORS`, `DEVBOX_FLOORS`) say what freezes each unit, and `HOLD` in the copy directory
(any text, a reason) pauses every new shard. On 2026-11-03 03:40Z a lane's cache held
`/mnt/durable`'s disk at 100%.

### The /mnt/durable route: the Azure snapshot

Reading `/mnt/durable` through its live disk held lanes' I/O for hours. The first pass came from
an incremental snapshot instead (the INFRA lead's, with a 72-hour read SAS in a 0600 file; never
on a command line, in the environment or a log). On sami-devbox:

1. `snapshot-ranges.py` lists the page blob's valid ranges; `snapshot-download.sh` fetches only
   those, each to a temporary file checked for its exact length **before** it is written into the
   sparse image on `/mnt/scratch`. The first run piped curl into dd and read only dd's status: a
   short GET left zeros (40 MiB inside a checksummed file), and the whole image was fetched again.
2. Check before the SAS is revoked: mount, then `sha256sum -c` a manifest that lives on the disk.
3. `snapshot-copy.sh mount` puts a dm-snapshot copy-on-write overlay (a file on `/mnt/scratch`)
   over the read-only loop and mounts that, so ext4 replays its journal without writing the
   image (`noload` left entries unreadable, "Bad message").
4. `snapshot-copy.sh copy` lists, filters (EXCLUDE), and copies; it checks no `.no-offbox` marker
   (5fa06c70, INFRA-702, took that check out). One rsync
   over 33.8 M `--files-from` entries spent hours on its file list: after a first pass,
   `snapshot-missing.py` (lstat of every entry against the target) lists what is left and
   `snapshot-finish.sh` copies it in 16 streams under one guard.
5. `snapshot-copy.sh verify`: per-group counts and bytes, and an rsync dry run.

Then the INFRA lead deletes the snapshot; shred the SAS file on both machines.

### Owners on the target

`tar -x` makes a parent directory that a shard does not carry as root. `pull.sh` runs
`fix-parents.py` after each extract: every root-owned parent of an extracted name gets the owner
of its nearest non-root ancestor. It must not look at ctime (12 shards extract at once, so a
parent often comes from another shard). For a tree already copied, list the root-owned entries,
take each one's owner from the source (leave those root owns there too), and run the list with
`apply-owners.py` inside the puller (`owner-fix.z` plus `owner-fix.go`; never from an ssh session).

### Delta passes

After the first pass, sessions move to sami-devbox and write there. A pass from an old box is
`rsync -aHAX --numeric-ids --update --mkpath`, never `--delete` and never `--inplace`, the
receiver as root under the guard (`--rsync-path="sudo .../cgroup-guard.sh run -- rsync"`), with
EXCLUDE and the scope files as filters. `--update` keeps a file that is newer on sami-devbox, but
brings back one that a session deleted there. So, per top-level tree, read fresh before each pass:

- `delta-busy.py` (on sami-devbox): trees a running process uses (cwd or open file) or that hold
  a file written after the end of the copy's own writes;
- `delta-plan.py`: skip those, and trees whose owner session (from the move table) has moved;
  copy the rest;
- `delta-run.sh PLAN SRC=DST`, in the capped unit, tree by tree, waiting while the monitor holds
  the disk. A tree whose owner's lanes now write on sami-devbox (leanperf's `/theorem*`) gets no
  pass until that owner says the old box still writes.

Repeat until a pass copies under 50 GiB.

### Scripts and logs

The scripts are in `devbox/bulk-copy/`: `mkshards.py` (shard lists from a `find` listing),
`upload.sh` (old box), `pull.sh` (sami-devbox), `monitor.sh` (old box), and the snapshot and
delta scripts above. All restart from their logs and skip work already done.

| What | Where |
| --- | --- |
| shard lists, upload log, monitor log, EXCLUDE, delta plans and logs | rocqperf `/mnt/durable/sami/devbox-copy/` (nothing on its `/mnt/nvme` or `/`); leanperf `~/devbox-copy/` |
| extract log (shard, bytes, times, result), snapshot-copy, owner-fix | sami-devbox `/mnt/nvme/sami/cutover/` (`bulk-copy.log`) |

### Every mass write runs under cgroup-guard; never stop the puller without the drain

A cgroup must never end holding millions of the inodes it wrote. When it does, this kernel
(7.0.0-1014-gcp, before torvalds f6988c90671e) moves them to the parent at 1-200 inodes/s,
slowing as it goes, and every umount and `sync` hangs behind it until a reset (2026-11-02, and
2026-11-03 12:05Z: `devbox-copy-snappar`, 15 rsyncs with `MemoryHigh=16G`, ended by itself
holding ~15 M inodes; 16G of slab is ~13 M XFS inodes, so `MemoryHigh` does not bound them, and
the reclaim before stop ran only for `pull-unit.sh stop`).

- **Any job that writes or chowns many files** (rsync, tar, cp, `chown -R`, `apply-owners.py`)
  runs as `cgroup-guard.sh run -- CMD`, once at the top of its cgroup; its header says how far the
  guard keeps the cgroup's slab down while CMD runs and when CMD ends, by itself or on INT/TERM.
  `snapshot-copy.sh copy` and `pull-unit.sh start` do this. A
  mass write in an ssh session's scope dies with the session: run it inside a guarded unit.
- **The puller**: one persistent unit, `devbox-copy-pull`, runs both pull loops; start it with
  `pull-unit.sh start`. **Never stop it except with `pull-unit.sh stop`**, which drains the
  cgroup first (`GUARD_CG=… cgroup-guard.sh drain`) and only then stops it. To pause the copy,
  stop the uploads on the old boxes, not the puller.
- Test of 2026-11-03 (198,279 files, 11 GiB): with the reclaim first, one `inode_switch_wbs`
  event in the 60 s after the stop and no hung umount. The guard's own tests:
  `scripts/tests/test_bulk_copy_cgroup_guard.py`.

Data a lane owns may be listed in `EXCLUDE`, which `upload.sh` refuses to start without, with
`exclude-filter.py`. It does not check `.no-offbox` markers: 5fa06c70 (INFRA-702) took that
check, and its `offbox-gate.py` call, out of `upload.sh` and `snapshot-copy.sh`, so a marked tree
copies like any other. The two copies off this machine that still refuse a marked tree are
`backup-shared-state` and `omp-teleport --host` (`scripts/no-offbox`'s docstring).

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
