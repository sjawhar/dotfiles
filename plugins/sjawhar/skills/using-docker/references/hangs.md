# A docker command that never returns

## `docker rm -f` or `docker inspect` hangs

`docker ps -a` still answering means the daemon is alive; a dead daemon fails both commands. A daemon that answers while `docker inspect <id>` hangs is stuck in the kernel unmounting that container's filesystem. Seccomp is not the cause: a dropped seccomp listener returns ENOSYS at once, while a stuck unmount waits.

Confirm it in `/proc` instead of guessing. Read the thread's `wchan` and `syscall` as root: where `kernel.kptr_restrict` is 1, an unprivileged `wchan` read prints `0`. Expect `wchan=sync_inodes_sb` and `syscall=166` (`umount2`):

```bash
# The daemon in this PID namespace: on a host whose agent boxes run their own dockerd,
# `pgrep -x dockerd` returns several PIDs, and the glob then reads none of this daemon's threads.
for t in /proc/$(sudo -n pgrep -x --ns $$ --nslist pid dockerd)/task/*; do
  awk '$3=="D"{f=1} END{exit !f}' "$t/stat" &&
    echo "$t wchan=$(sudo -n cat "$t/wchan") syscall=$(sudo -n cut -d' ' -f1 "$t/syscall")"
done
```

- Do not retry the removal: each try blocks another daemon thread in the same wait.
- Do not restart the daemon: only this one container is stuck, and a restart stops every other session's containers.
- Do not trust "healthy" from `docker ps`. `grep -l <container-id> /proc/[0-9]*/cgroup` printing nothing means the container's init is already gone, whatever `docker ps` says.
- The hang clears when the unmount finishes, or not until a reboot. Send the user the container id and the thread line above, leave the container alone, and carry on with the rest of your task.
- The unmount waits for a sync of the whole filesystem under the daemon's data, since overlayfs syncs its upper filesystem when it unmounts, so every other writer on that filesystem sets how long it takes. `time sync -f /var/lib/containerd` measures that wait (`/var/lib/docker` where `docker info` shows no containerd image store). Minutes there point at that filesystem's write load or free space (XFS under 5% free), not at the daemon.
