#!/usr/bin/env python3
"""Owner proxy for Sami, 2026-12-16. Run as root so every process is visible.

Writes /home/sami/.local/state/owner-cover/tmp-guard.txt with two kinds of line:
  TREE <dir>   never delete anything at or below <dir>
  FILES <dir>  never delete a regular file directly inside <dir> (subdirectories still walked)

Rules, for paths under /tmp and /mnt/scratch/sami/tmp:
  cwd of a process      -> TREE of the cwd (relative paths reach below it)
  executable            -> TREE of the executable's tool root (parent of its bin dir)
  an open file          -> FILES of its directory (siblings a tool may reopen by path)
A TREE that would be a root itself, or above it, becomes FILES of that root instead, so one
process sitting in /tmp does not freeze the whole of /tmp.
"""
import os
import sys

ROOTS = ["/tmp", "/mnt/scratch/sami/tmp"]
OUT = "/home/sami/.local/state/owner-cover/tmp-guard.txt"


def under(p):
    return any(p == r or p.startswith(r + "/") for r in ROOTS)


def is_root_or_above(p):
    return any(r == p or r.startswith(p.rstrip("/") + "/") for r in ROOTS)


tree, files = set(), set()


def add_tree(d):
    # every path passed here is under a root; a root itself gets FILES, never TREE
    if d in ROOTS:
        files.add(d)
    else:
        tree.add(d)


procs = fds = errs = 0
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    procs += 1
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd").removesuffix(" (deleted)")
        if under(cwd):
            add_tree(cwd)
    except OSError:
        errs += 1
    try:
        exe = os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)")
        if under(exe):
            d = os.path.dirname(exe)
            add_tree(os.path.dirname(d) if os.path.basename(d) == "bin" else d)
    except OSError:
        errs += 1
    try:
        names = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        errs += 1
        continue
    for fd in names:
        fds += 1
        try:
            t = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if t.startswith("/"):
            t = t.removesuffix(" (deleted)")
            if under(t):
                files.add(os.path.dirname(t))

with open(OUT, "w") as f:
    f.write(f"# processes={procs} fds={fds} read_errors={errs} uid={os.getuid()}\n")
    for d in sorted(tree):
        f.write(f"TREE {d}\n")
    for d in sorted(files):
        f.write(f"FILES {d}\n")
print(f"processes={procs} fds={fds} read_errors={errs} tree={len(tree)} files={len(files)} uid={os.getuid()}")
os.chmod(OUT, 0o644)
