# Finding where the space went, and what writes now

Read this before you size, rank or watch disk use, or before you delete by a pattern or with `find`. `SKILL` is set in SKILL.md.

## Where the space is

- Rank directories with one `du -xsm <dirs>` run, which counts a hard-linked file once, never by adding up `du --max-depth=N | sort -rn | head`, whose rows overlap.
- Rank by allocated blocks, never apparent size: a sparse file (a test fixture, an agent box disk image) claims bytes it does not hold. `du` is allocated by default; `du -b`, `du --apparent-size`, `find -printf %s` and `stat -c %s` are apparent. For a per-file figure, `find -printf '%b'` gives 512-byte blocks.
- A tree too large to walk at once: `sudo python3 $SKILL/scripts/disk_attribution.py <roots>` (its `--help` has the options, the output file among them), under `systemd-run` when it can outlive a tool call.
- Never run one `du` of everything: `du -d` and `du -t` bound what it prints, not what it reads, so it still walks the whole disk. Size suspected paths one at a time, as a unit that survives your session and loses every IO race: `systemd-run --user --unit=<name> -p Nice=19 -p IOWeight=10 bash -c 'du -xsm <paths> > <outfile>'` (from a box this runs on the host: `box-mounts.md`). Ask each session for the `du -xsm` of its own paths rather than walking everyone's trees.
- What appeared: `find <roots> -xdev -cmin -<minutes>` counts every file whatever its size and dates it by ctime. `find -size +500M` misses a flood of small files, and mtime cannot date an arrival: gzip, `cp -p`, `tar -p` and `rsync -a` copy it from the source.
- Deleted but open: `lsof +L1`, counting each path once (it prints a line per process). `du` cannot see such a file, so totals that do not add up are usually this. Let the process exit rather than deleting more.
- Broken links: `find <roots> -xdev -xtype l`. They hold no data; they show where a deleted tree left links to it.
- Measure a cleanup by `du` of the paths you removed, before and after, not by a `df` delta: other sessions free and write in the same window. Where you read `df`, read `df <path>`; a removal under another mount leaves `/` unchanged.

## What writes now

- Rank writers by `write_bytes` in `/proc/<pid>/io`, read twice a sample apart, as root (other users' processes are unreadable otherwise). Count as a steady writer only a process that leads both samples: one sample can catch a burst.
- Name the file a writer grows: the files `/proc/<pid>/fd` links to, sized twice, minutes apart.
- What holds the CPU: `ps -eo comm,pcpu --sort=-pcpu`, summed by command name, where a fan-out of one name hides.
- A write sample says who writes now, not who holds the space. Rank owners by each session's `du -xsm` of its own paths; rank a process by sizing the files it holds open twice, minutes apart.
- A watcher reports the extreme of its samples, not the extreme. Give the interval with the number ("the lowest of 60 one-minute samples"). For a bound that misses nothing, read a counter that accumulates: `total=` in `/proc/pressure/io`, or an ENOSPC in the kernel log.
- A shared volume sawtooths as sessions write and delete. A rate needs a window longer than one cycle: take a reading a full cycle later, or show that the floor moves.
- Write throughput far above any change in free space is write-then-delete churn, not a runaway writer.
- When free space falls and no tree you size grows, the growth is spread over many small files or made where your instruments cannot look. `fatrace` and `fanotify` see writes through one mount only, so they miss what a session writes through its private mount namespace, what a box writes through its bind mounts, and loop-device writes into box disk images; their net-zero is not evidence. On XFS, `sudo python3 $SKILL/scripts/xfs_net_writers.py <mount>` ranks writers by the space they still hold a minute later, per cgroup and per inode, whatever the mount or namespace.

## Deleting by pattern or with `find`

- Give every `find ... -delete` or `-exec rm` a `-mindepth 1`: `find` tests the starting directory too, and has deleted the directory it was told to clean inside.
- A prefix is not ownership. `base_`, `now_`, `merged_`, `v1`, `emit` and `tmp` are names every session picks. Never delete by a glob in a shared directory (such as `/tmp`) or in a box's own tree, whose bind-mount sources are live (`box-mounts.md`): name each entry you delete, or delete a directory you made. Anywhere else, where a cleanup must use a pattern, `ls` the matches and read them before you remove any: `rm` prints nothing it took.
