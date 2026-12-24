#!/usr/bin/env python3
"""Net new space per writer on an XFS filesystem, as root.

Traces the tracepoint xfs:xfs_iomap_alloc (blocks a buffered, direct or loop-device write
reserves or allocates) per inode and cgroup for SECS seconds, waits SETTLE seconds, then asks
XFS which of those inodes still exist (`xfs_io bulkstat_single`). A writer's net is the sum,
over its surviving inodes, of min(blocks now, blocks allocated in the window); a temporary
file deleted before the check counts zero. This sees writes made through any mount of the
filesystem, including a session's private mount namespace, a box's bind mounts and the loop
devices behind box disk images, which fatrace and per-path sizing miss.

Usage: xfs_net_writers.py <mountpoint> [--secs 60] [--settle 45] [--top 20]
Needs bpftrace and xfs_io. Under heavy load bpftrace takes tens of seconds to attach, and it misses
what is written before then: a control write must start well inside the window (on 2026-12-24 one
5 s in was missed, one 45 s into a 70 s window was found). Map an inode it lists to a path with the
files processes hold open (`/proc/<pid>/fd`) or a loop device's `/sys/block/loop*/loop/backing_file`.
"""
import argparse
import collections
import os
import re
import subprocess
import time

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("mount")
ap.add_argument("--secs", type=int, default=60)
ap.add_argument("--settle", type=int, default=45)
ap.add_argument("--top", type=int, default=20)
a = ap.parse_args()

st = os.stat(a.mount)
kdev = (os.major(st.st_dev) << 20) | os.minor(st.st_dev)  # the kernel's dev_t, as tracepoints print it
bsize = os.statvfs(a.mount).f_bsize  # blockcount and bulkstat bs_blocks are filesystem blocks
prog = f"""
tracepoint:xfs:xfs_iomap_alloc /args->dev == {kdev}/ {{ @i[args->ino, cgroup] = sum(args->blockcount); }}
interval:s:{a.secs} {{ exit(); }}
"""
env = dict(os.environ, BPFTRACE_MAX_MAP_KEYS="4000000")  # the default 4096 keys fill in seconds
t0 = time.time()
raw = subprocess.run(["bpftrace", "-e", prog], capture_output=True, text=True, env=env, check=True).stdout
alloc = collections.Counter()
owner, best = {}, {}
for m in re.finditer(r"@i\[(\d+), (\d+)\]: (\d+)", raw):
    ino, cg, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
    alloc[ino] += b
    if b > best.get(ino, -1):
        best[ino], owner[ino] = b, cg
if not alloc:
    raise SystemExit("UNKNOWN: the trace recorded no allocation; check the mount and that bpftrace attached")
time.sleep(a.settle)
cur = {}
inos = sorted(alloc)
for i in range(0, len(inos), 1500):
    out = subprocess.run(["xfs_io", "-r", "-c", "bulkstat_single " + " ".join(map(str, inos[i:i + 1500])), a.mount],
                         capture_output=True, text=True).stdout
    ino = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("bs_ino = "):
            ino = int(line.split("= ")[1])  # a freed inode prints the next allocated one instead
        elif line.startswith("bs_blocks = ") and ino is not None:
            cur[ino] = int(line.split("= ")[1])
            ino = None
names = {}
for dp, _, _ in os.walk("/sys/fs/cgroup"):
    try:
        names[os.stat(dp).st_ino] = dp.removeprefix("/sys/fs/cgroup") or "/"
    except OSError:
        pass
gross, net = collections.Counter(), collections.Counter()
survivors = []
for ino, b in alloc.items():
    gross[owner[ino]] += b * bsize
    if ino in cur:
        keep = min(cur[ino], b) * bsize
        net[owner[ino]] += keep
        survivors.append((keep, ino, owner[ino]))
mins = (time.time() - t0 - a.settle) / 60
print(f"traced {mins:.1f} min, checked {a.settle}s later: {len(alloc)} inodes, {len(survivors)} still exist; "
      f"allocated {sum(gross.values()) / 2**30:.2f} GiB, still held {sum(net.values()) / 2**30:.2f} GiB")
for cg, v in net.most_common(a.top):
    print(f"NET {v / 2**30:8.2f} GiB  allocated {gross[cg] / 2**30:8.2f}  {names.get(cg, f'cgroup id {cg} (gone)')}")
for keep, ino, cg in sorted(survivors, reverse=True)[:a.top]:
    print(f"INODE {keep / 2**30:8.3f} GiB  {ino}  {names.get(cg, f'cgroup id {cg} (gone)')}")
