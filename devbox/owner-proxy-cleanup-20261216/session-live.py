#!/usr/bin/env python3
"""Owner proxy for Sami, 2026-12-16. Run as root. Writes the names of session-tmp directories that
any process uses: its cwd, executable or an open file inside, or any environment variable naming
it. One name per line, with a header line giving what was read."""
import os
import sys

BASE = "/mnt/scratch/sami/session-tmp"
OUT = "/home/sami/.local/state/owner-cover/session-live.txt"


def top(p):
    return p[len(BASE) + 1:].split("/", 1)[0] if p.startswith(BASE + "/") else None


live, procs, fds = set(), 0, 0
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    procs += 1
    for what in ("cwd", "exe"):
        try:
            t = top(os.readlink(f"/proc/{pid}/{what}").removesuffix(" (deleted)"))
            if t:
                live.add(t)
        except OSError:
            pass
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            for kv in f.read().split(b"\0"):
                v = kv.split(b"=", 1)[-1].decode("utf-8", "replace")
                if BASE + "/" in v:
                    for part in v.split(":"):
                        t = top(part)
                        if t:
                            live.add(t)
    except OSError:
        pass
    try:
        names = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        continue
    for fd in names:
        fds += 1
        try:
            t = top(os.readlink(f"/proc/{pid}/fd/{fd}").removesuffix(" (deleted)"))
            if t:
                live.add(t)
        except OSError:
            pass
ok = procs >= 1000 and fds >= 10000 and os.getuid() == 0
with open(OUT, "w") as f:
    f.write(f"# processes={procs} fds={fds} uid={os.getuid()} ok={ok}\n")
    f.write("\n".join(sorted(live)) + "\n")
os.chmod(OUT, 0o644)
print(f"processes={procs} fds={fds} live={len(live)} ok={ok}")
sys.exit(0 if ok else 1)
