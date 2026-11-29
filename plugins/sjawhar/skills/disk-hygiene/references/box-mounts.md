# Mounts, agent box storage and box bind-mount sources

Read this before you move data onto a mount, count on data on a mount to survive a machine stop, choose where temp output goes in an agent box, or delete anything in a box's own tree.

## Which mounts survive a machine stop

A mount's name does not say: `/mnt/nvme` has been a persistent disk on one machine and local NVMe, empty after a stop, on another. Read the device before you move data onto a mount or treat anything on it as safe. Name the machine with the mount.

- Read the devices under the mount: `lsblk -s -no NAME,MODEL,TYPE "$(findmnt -no SOURCE <mount>)"`, or `sudo nvme list`. On Google Cloud a persistent disk's model is `nvme_card-pd` and a local SSD's is `nvme_card<N>`. On Azure a managed disk shows as `MSFT NVMe Accelerator` with serial `00000` and a local one as `Microsoft NVMe Direct Disk`; an empty `/dev/disk/azure/data/by-lun` does not mean there is no data disk, because an NVMe data disk is not listed there. The surest check on Azure: a managed disk shares a controller with the namespace `/dev/disk/azure/os` points at, and that OS disk survives a stop.

## Inside an agent box

- `/mnt/scratch` in a box is the container overlay, not the local SSD. The SSD reaches a box only as its own filesystem: `/tmp` and `$HOME` live in the box's sparse disk image.
- Put a large sort, extract or build in box `/tmp`. When it fills, grow the image online with `agentbox grow` (its usage gives the arguments); never move `TMPDIR` to a `--dir` path, which is a disk every session on the host shares.
- Check a mount from inside the namespace that writes to it (`findmnt -T <path>`, `stat -f <path>`), never from the host.
- From a box, `systemd-run --user` starts its command on the host, through the relayed session bus (`agentbox/README.md`), where the box's own paths (`/tmp`, `$HOME`) are other files. Never run a delete or `apply` that way; run a long one as a named bash service, or with `setsid <cmd> </dev/null >log 2>&1 &`.

## Box bind-mount sources

The box's directory on the host holds the live source of the box's `~/.omp/run` bind mount (`findmnt -T ~/.omp/run` names it). It holds no repository but is not scratch: deleting it breaks omp's daemon broker for the whole box.

- Symptom: `findmnt -T <path>` or `/proc/self/mountinfo` shows the mount's source as `…//deleted`.
- Fix: make the directory again, `sudo umount` the stale target, then `sudo mount --bind` it back. The directory alone does not reattach.
- Never delete by a glob in a box's tree: name each entry you delete, or delete a directory you made.
