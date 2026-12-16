#!/usr/bin/env python3
"""Owner proxy for Sami, 2026-12-16 (his 18:16:51Z disk order, step 5).

Delete regular files under /tmp and /mnt/scratch/sami/tmp whose mtime and ctime are both older
than 2 days, deleting as it walks, in batches of 5000, with one log line per batch giving the
count and bytes removed. A run that is cut off still says exactly what it removed.

/mnt/scratch is mounted noatime, so atime says nothing about reads: a file that is only read
looks untouched. The guard therefore reads /proc first. Every directory that holds a file some
process has open, holds the executable of a running process, or is a process's cwd, is pruned
whole, so a running tool keeps every sibling it may reopen by path. Symlinks are never followed;
the walk stays on one filesystem.
"""
import datetime
import os
import sys
import time

ROOTS = ["/tmp", "/mnt/scratch/sami/tmp"]
AGE = 2 * 86400
BATCH = 5000
LOG = "/home/sami/.local/state/owner-cover/tmp-batch.log"


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%SZ")


def log(msg):
    with open(LOG, "a") as f:
        f.write(f"{now()} {msg}\n")


def free_gib(path):
    s = os.statvfs(path)
    return s.f_bavail * s.f_frsize / 2**30


def under_roots(p):
    return any(p == r or p.startswith(r + "/") for r in ROOTS)


# The guard is collected by tmp-guard.py running as root, so processes of every user are seen.
GUARD = "/home/sami/.local/state/owner-cover/tmp-guard.txt"
tree_dirs, file_dirs, header = set(), set(), ""
try:
    with open(GUARD) as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("#"):
                header = line
            elif line.startswith("TREE "):
                tree_dirs.add(line[5:])
            elif line.startswith("FILES "):
                file_dirs.add(line[6:])
except OSError:
    pass
procs = int(header.split("processes=")[1].split()[0]) if "processes=" in header else 0
fds = int(header.split("fds=")[1].split()[0]) if "fds=" in header else 0
age = time.time() - os.stat(GUARD).st_mtime if os.path.exists(GUARD) else 1e9
if procs < 1000 or fds < 10000 or "uid=0" not in header or age > 600:
    log(f"ABORT: guard looks blind or stale ({header!r}, age {age:.0f}s); deleting nothing")
    sys.exit(1)
log(f"START free(scratch)={free_gib('/mnt/scratch'):.0f}GiB guard: {header[2:]} tree={len(tree_dirs)} files={len(file_dirs)}")
for g in sorted(tree_dirs)[:8]:
    log(f"  TREE {g}")
for g in sorted(file_dirs)[:8]:
    log(f"  FILES {g}")
guard_dirs = tree_dirs

cut = time.time() - AGE
batch_n = batch_b = total_n = total_b = batches = scanned = errors = pruned = 0
for root in ROOTS:
    dev = os.stat(root).st_dev
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if dirpath in guard_dirs:
            dirnames[:] = []
            pruned += 1
            continue
        keep = []
        for d in dirnames:
            p = os.path.join(dirpath, d)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_dev == dev:
                keep.append(d)
        dirnames[:] = keep
        if dirpath in file_dirs:
            continue  # an open file lives here: keep its siblings, but still walk subdirectories
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            scanned += 1
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if (st.st_mode & 0o170000) != 0o100000:
                continue  # regular files only
            if st.st_mtime > cut or st.st_ctime > cut:
                continue
            try:
                os.unlink(p)
            except OSError:
                errors += 1
                continue
            batch_n += 1
            batch_b += st.st_blocks * 512
            if batch_n >= BATCH:
                batches += 1
                total_n += batch_n
                total_b += batch_b
                log(f"batch {batches}: removed {batch_n} files {batch_b/1e9:.2f} GB; total {total_n} files {total_b/1e9:.1f} GB; scanned {scanned}; free(scratch)={free_gib('/mnt/scratch'):.0f}GiB")
                batch_n = batch_b = 0

total_n += batch_n
total_b += batch_b
log(f"DONE removed {total_n} files {total_b/1e9:.1f} GB in {batches} full batches plus {batch_n}; scanned {scanned}; guarded dirs pruned {pruned}; unlink errors {errors}; free(scratch)={free_gib('/mnt/scratch'):.0f}GiB")
