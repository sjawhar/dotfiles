# agentbox

agentbox runs each agent session in its own disposable [Sysbox](https://github.com/nestybox/sysbox) container (a
"box"). One command, `scripts/agentbox new`, starts the box and the session in it.

- The box gets a git clone of its own of each repository you name, and works in the first one. The clone is
  made over the network from the `origin` URL of `~/src/<repo>`, so commits you have not pushed are not in it.
- It mounts an allow-list of your home directory (`agentbox/mounts`): omp state, language caches, cloud
  configs and similar. A home path that is not on the list is writable in the box but is lost with it.
- Its tools are its image's: Sami's pod image (theorem-labs/sami `devpods/`), which `agentbox/Dockerfile`
  names in `POD_IMAGE`, so a session has the same tools in a box as in a pod. A mise pin the image leaves
  out installs in the box at its first call and is lost with the box. The host's mise store (`~/.mise`,
  `~/.cache/mise`, `~/.config/mise`) and mise's rust homes (`~/.cargo`, `~/.rustup`) are not mounted, so a
  write there stays in the box. The host's own tools in `~/.local/bin` come last on the box's `PATH`.
  mise trusts the box's own directory, which holds its clones, beside the roots the image's global config
  trusts, as the host's mise trusts `~/src` (`agentbox/entrypoint.sh`); a mise config anywhere else in the box
  stays untrusted.
- Host services come in through relays: the session bus (so the GNOME keyring, and every tool that keeps its
  login there, work unchanged), the cloud metadata service, the Envoy API, the host's tmux server, and the
  [forward](../forward/) channels, which carry the laptop's YubiKey (PC/SC) and browser. The secretsd socket is
  bind-mounted.
  Through the relayed bus, `systemctl --user` in a box acts on the host's units, while `journalctl`, `pgrep` and
  `/sys/fs/cgroup` answer about the box: a unit `systemctl --user` reports active can show no journal and no process
  in the box. The bus relay refuses the calls that hand the host's systemd a box pid
  (`scripts/agentbox-bus-relay`'s docstring names them and the errors they get): a box pid names a different
  process on the host, and Chromium's start-up scope request from a box moved a host omp out of its memory
  ceiling. A box caps its own runs with `shims/systemd-run`.
- Root in the box is an unprivileged user on the host, so `sudo apt-get install`, an inner Docker daemon and
  nested containers work without host privileges.
- A box's `/proc` lists only the box's processes. A tool in a box that sweeps scratch by testing pids in its own
  `/proc` reads every host run as dead, so a sweeper keeps what it cannot prove dead, and an in-box tool's `TMPDIR` never points at a host run's, or the reverse.
- Each box has its own CPU, memory, process and disk limits. When it ends, its private files are deleted,
  including uncommitted changes and commits no remote has. Push or copy what you want to keep into a host
  directory before the session ends. The collector removes boxes whose launchers died.
  Run [`path-outlives-box`](../scripts/path-outlives-box) on an existing path to check its backing mount.
  `BOX` means the path survives an in-place session restart but is deleted with the box.
- When a container stops, its launcher normally closes the box. If the Docker daemon restarts with
  `live-restore` on, the container keeps running and the launcher attaches again in the same pane.
  If Docker does not answer within `AGENTBOX_REATTACH_WAIT`, the launcher leaves the box running
  and prints the commands to attach or stop it. A launcher keeps the code it started with.
  `agentbox adopt <box>` can put a running box under the current launcher in its own pane.
- A named resume checks whether the session's box lost `docker exec` after a Sysbox restart.
  For that failure, recovery checks the saved session and shuts it down gracefully. It starts the
  same container again with its files and mounts, then resumes the saved session ID. The container
  stop ends background processes and nested containers. If a stopped box's final report is missing
  or identifies a different session or transcript, recovery preserves the box and reports the
  saved session and recovery record path. Leave the old launcher's Docker waiter paused to keep
  the box's private files. For other interrupted recoveries, retry on the host with
  `agentbox recover-exec <box|session-id>`.
- When the host has the session database route, a new box uses the host's Cloud SQL Auth Proxy and
  writes omp transcripts directly to `omp_sessions`, including with `--no-host-writes`. Otherwise
  it uses file storage. An in-place restart or same-host re-box keeps the stored path and session
  ID. `agentbox move --to` refuses SQL-backed sessions before stopping them: that move copies
  transcript files, which may be absent or stale. Use `theorem-session launch --move store:<session-id>`
  to move a SQL-backed session into a pod from `omp_sessions` under the same ID. See
  [the session store guide](../README.md#omp-session-store) for adoption, when an implicit resume
  starts a new ID, and how to import or resume the original session by name.
- A box made without the route (before the host had one, or by
  `agentbox new -e OMP_SESSION_STORAGE=file`) keeps its session on file storage. `agentbox restart` in the box,
  `agentbox restart <box>` on the host and `agentbox move --self` resume it on file storage, as they
  resume a SQL-backed session on SQL; `move --self` gives the new box `-e OMP_SESSION_STORAGE=file`.
  Before an in-place restart, the runner checks that it can read the transcript. A runner with
  `launcherRefusal` also asks `scripts/agent-session` whether it would start the relaunch.
  Either refusal leaves omp running and says why.
- An in-place restart keeps the box's key, under which the listener knows the session, and its Envoy
  registration proof in `~/.omp/agent/envoy-proofs/<session id>` (part of `~/.omp`, which the host
  and every box share), so the session registers again by itself. A new box registers it under
  another key, which the listener takes only with that proof, so `agentbox move --self` refuses a
  session with no proof before it hangs omp up: run `agentbox restart` first, which records one.
- Any other omp launch in a box without the route refuses and prints a host command. Run it after
  that box exits: it starts a replacement with the route and the recorded transcript. A box-owned
  repository gets a new clone, not the old box's uncommitted changes.
  Replace any marked field with the original workspace or transcript. A named resume refuses
  a second copy of a session that is still running, even if PostgreSQL already has a copy.
- Use the installed `~/.dotfiles/scripts/agentbox` with the machine's home. `agentbox new` refuses
  an alternate checkout with that home before starting a container, because boxes share the
  host's writable omp configuration. Use a separate home to test an alternate checkout.
- The Omp shim in the pod image delegates to the installed host shim in new boxes. It cannot
  regenerate the host's Omp settings from the image checkout. Boxes already running on an old
  image need to be re-created to pick up this mount; `agentbox restart` does not replace mounts.

This is part of Sami's dotfiles, not a stand-alone tool. It expects a host set up by this repository's
`install.sh`. (`devbox/gce-host.sh` is for Sami's own Google Cloud devbox only: it needs its disks and must run
before `install.sh`.) The commands that test a change to a box, and the rules for changing one, are in
[AGENTS.md](AGENTS.md).

## What the host must have

| Requirement | Why | Set up by |
| --- | --- | --- |
| Ubuntu 24.04, x86-64, kernel 6.8 or later | the Sysbox `installers/sysbox.sh` pins supports it | the OS |
| Host user with uid 1000 | the session in the box runs as uid 1000 (`ubuntu`), and bind mounts keep the host's owners, so another uid likely cannot write its mounted home paths (not tested) | the OS |
| Passwordless `sudo` for `mount`/`umount`, and on a Google Cloud VM for writing and loading a systemd-resolved drop-in and for reading which process listens on the gateway (`ss -p`) | each box's disk image is loop-mounted with `sudo -n mount -o loop`; without it, start boxes with `--disk 0` (no disk limit), and run `doctor` with `AGENTBOX_DISK=0`. On a Google Cloud VM whose host resolves through systemd-resolved, no box starts until the drop-in is written (**DNS**, below) | your sudoers |
| Tailscale, joined to your tailnet | boxes resolve names through Tailscale's resolver first, or through the host's own resolver on a Google Cloud VM (**DNS**, below) | Tailscale's own install; `installers/tailscale.sh` works only on Sami's devbox |
| Docker Engine, and your user in the `docker` group | runs the boxes | `installers/docker.sh`; log in again after it adds you to the group |
| Sysbox CE at `installers/sysbox.sh`'s pin, registered as the Docker runtime `sysbox-runc` | every box runs under it | `installers/sysbox.sh` |
| The dotfiles at `~/.dotfiles` (boxes always mount that path) | the launcher reads the image source, the mounts list and `agent-secrets/` from there | `git clone https://github.com/sjawhar/dotfiles ~/.dotfiles`, then `~/.dotfiles/install.sh` |
| Pull access to the registry of `agentbox/Dockerfile`'s `POD_IMAGE` | the first build of the image pulls it | Docker's credential helper for that registry (`gcloud` for Artifact Registry) |
| Repository checkouts under `~/src` (or `AGENTBOX_SRC`) | `agentbox new <repo>` reads the `origin` URL of `~/src/<repo>` and clones that remote; a checkout with no `origin` is refused | you |
| A systemd user manager, with lingering on | the relays run as transient user units (`systemd-run --user`) | `loginctl enable-linger $USER` |
| A session bus at `/run/user/$UID/bus` | relayed into the box for the keyring | a login session or lingering |
| secretsd listening on `/run/user/$UID/secretsd.sock` | `agentbox new` stops without it | `installers/secretsd.sh` (it skips when mise has no `secretsd` binary) |
| `git`, `socat`, `jq`, `python3`, `ss` (iproute2) | clones, relays and launcher | `sudo apt-get install -y git socat jq python3 iproute2` |
| The `agent-secrets` helper with a live launcher credential, or a `gh-app.<profile>.key-secret` in `~/.config/git/config` | git in the box, and the clone `agentbox new` makes, get GitHub tokens from `shims/gh-app-token`; with neither, every github.com credential request fails, so private repositories cannot be cloned | `installers/agent-secrets.sh`, then `scripts/agent-secrets-login <email>` once per machine; `shims/gh-app-token --help` for `key-secret` |
| Optional: `forward serve` running | YubiKey and browser access from the box | `forward/` |

### Install Sysbox

Sysbox's own guide is [Sysbox CE install for Ubuntu](https://github.com/nestybox/sysbox/blob/master/docs/user-guide/install-package.md).
Install Docker first: the package registers its runtime in `/etc/docker/daemon.json` and restarts Docker.
That restart stops running containers. On a machine with this repository, run:

```bash
sudo bash ~/.dotfiles/installers/sysbox.sh
```

On any other machine, the same steps by hand (version and sha256 from the
[v0.7.1 release](https://github.com/nestybox/sysbox/releases/tag/v0.7.1)):

```bash
curl -fsSLO https://github.com/nestybox/sysbox/releases/download/v0.7.1/sysbox-ce_0.7.1.linux_amd64.deb &&
echo "9d6d5484f980d0a17f86c492c1262015c2afb66280bdb97215b79fde6a0261c5  sysbox-ce_0.7.1.linux_amd64.deb" | sha256sum -c - &&
if sysbox_state="$(dpkg-query -W -f='${db:Status-Want} ${db:Status-Status}' sysbox-ce 2>/dev/null)" &&
   { [ "${sysbox_state##* }" != not-installed ] || [ "${sysbox_state%% *}" = hold ]; }; then
  echo "dpkg already knows sysbox-ce: $(dpkg-query -W -f='${Status} ${Version}' sysbox-ce | sed 's/ $//'). These steps are for a machine where dpkg does not know sysbox-ce and nothing holds it; run 'sudo bash ~/.dotfiles/installers/sysbox.sh' from a dotfiles checkout instead." >&2
  false
fi &&
sudo apt-get satisfy -y --no-install-recommends "$(dpkg-deb --field sysbox-ce_0.7.1.linux_amd64.deb Pre-Depends)" "$(dpkg-deb --field sysbox-ce_0.7.1.linux_amd64.deb Depends)" &&
sudo dpkg -i ./sysbox-ce_0.7.1.linux_amd64.deb
```

Both ways install the package's dependencies with apt and the checked file itself with `dpkg -i`:
apt given the `.deb` file can install a configured source's copy of the same version instead
([Debian bug #1058934](https://bugs.debian.org/1058934)). The 0.7.1 file has both a `Pre-Depends`
and a `Depends` field; for a file that lacks one, leave that argument out, because `apt-get satisfy`
refuses an empty one. These steps are for a machine where dpkg does not know sysbox-ce and nothing
holds it. The block after the `sha256sum` check reads dpkg's want and status in one `dpkg-query`
call, and prints them and stops, installing nothing, in two cases: dpkg knows sysbox-ce in a state
other than `not-installed` (installed, unpacked, half-configured, or configuration files only), or
the package is on hold, which includes a hold with nothing installed (`hold ok not-installed`). Run
`installers/sysbox.sh` there, which handles those states.

You do not edit Docker's configuration by hand, and `sysbox-runc` need not be the default runtime:
`scripts/agentbox` passes `--runtime sysbox-runc` itself. Check it:

```bash
sysbox-runc --version
docker info --format '{{json .Runtimes}}' | grep -q sysbox-runc && echo "sysbox-runc registered"
```

### Check the host

```bash
lsb_release -ds; uname -r                       # Ubuntu 24.04, kernel 6.8 or later
docker version --format '{{.Server.Version}}'
test -S /run/user/$(id -u)/bus && echo "session bus ok"
test -S /run/user/$(id -u)/secretsd.sock && echo "secretsd ok"
systemctl --user is-system-running
~/.dotfiles/scripts/agentbox doctor             # every check, host side and box side
```

Run `agentbox doctor` on the host, not in a box.

## Build the image

You need not build by hand: `agentbox new` builds the image the first time. The tag is a hash of the image's
source files (`image_tag` in `scripts/agentbox`), so an edit makes a new image on the next launch, a new
`POD_IMAGE` among them. To build now, and list the running boxes that use an older image:

```bash
~/.dotfiles/scripts/agentbox rebuild
```

`scripts/docker-registry-auth-check`'s docstring says how to check a registry's credential route.

## Start and manage boxes

`scripts/agentbox` with no argument prints its usage; its header and `scripts/agentbox move --help` say the rest.
`scripts/agentbox` sets the defaults and caps of `--memory`, `--cpus`, `--pids` and `--disk`, each with its reason,
and the free space a new box image needs. `grow` runs on the host.
Under the CPU quota, wall time is not cost: work that wants more cores waits out the rest of each period.
Before you call work in a box slow, read its CPU time and `/sys/fs/cgroup/cpu.stat` (`nr_throttled`, `throttled_usec`).
Before you ask for more CPU, list your own processes, finished subagents' leftovers included (`ps` twice: supervisors respawn), and compare 30-second `cpu.stat` deltas; stop a runner before its children, and check that each one stopped.
Then raise one box (`agentbox new --cpus N`), or run the parallel work on the host, as a transient scope over ssh.

## What it assumes about the host

- **Box disk.** A sparse ext4 image mounted at `<boxes>/<box>` holds the box's clones, private home,
  `/tmp`, `/work` and `/mnt/scratch/<host-user>`. The last two paths bind the `work` and `scratch` directories
  on that box's disk; they do not mount the host's scratch disk or another box's files.
  Build caches, including the Go build and module caches, live under `/mnt/scratch/<host-user>/cache`;
  Go's build temporary files and other temporary files default to `/tmp`.
  With `--disk 0` or `--disk none`, the launcher keeps scratch, work and the caches in a private directory beside
  the images instead, without a disk limit. The launcher removes that directory when the box is deleted.
  The launch and resume checks are `test_new_box_binds_only_its_own_scratch_and_work` and
  `test_resumed_box_binds_only_its_own_scratch_and_work` in `scripts/tests/test_agentbox_dirs.py`.
- **Host mounts.** `~/src`, `~/.dotfiles`, the home paths in `mounts`, `/mnt/durable/<host-user>` when present,
  and paths named or inferred with `--dir` are host files. Some services also get specific host binds, such as
  the compute inventory under `/mnt/nvme/<host-user>`. The whole `/mnt/nvme/<host-user>` directory is not mounted.
  Shared configuration and SSH state are writable. Docker state is a complete host snapshot in the private
  home. A later host Docker login needs a new box.
  In a box, `agent-workspace` uses a named host directory for kept worktrees, not the private `/work`.
  If a saved launch named host scratch, `/work` or another box's directory, the new launcher refuses that
  bind. Resume with `agentbox new --dir <host-directory> -- omp --resume <session-id>` from a directory
  that outlives the box.
  For `agentbox move --self --dir`, use the resolved host path: a box cannot resolve a host symlink
  that has not been mounted into it.
  The launcher preserves home symlinks that point into `~/.dotfiles` instead of binding their
  target files. The session image can replace `~/.gitconfig` with its own configuration on startup.
  Own-host GitHub and Azure configuration is visible. App/machine defaults and existing login approvals stay unchanged.
  The host's `~/.config/gitleaks` is mounted read-only if it exists when a box starts.
  Install the Legion push rules there before launching the box.
- **Container writable layer.** Files not covered by a bind or a runtime mount, such as `/mnt/nvme/<host-user>/session-tmp`
  when it has not been named with `--dir`, land in the container's writable layer. On the dev box this uses the
  host's `/mnt/nvme`, outside the box disk limit. The inner Docker store is a separate disposable volume.
- **The user.** The session runs as `ubuntu` (uid 1000). To host daemons a box process is a subordinate uid,
  not yours, which is why the session bus, tmux and the metadata service reach the box through relays.
- **Metadata service.** A relay on the box network's gateway reaches `169.254.169.254`. On a Google
  Cloud VM (`scripts/on-google-vm`) it is `scripts/agentbox-gce-metadata-relay`, which rewrites the Host header,
  and the box gets `GCE_METADATA_HOST`, `GCE_METADATA_ROOT` and `GCE_METADATA_IP`, so gcloud and Google client
  libraries act as the VM's service account, or as the account `~/.config/agent-identity/account` names, whose
  tokens the relay mints (`installers/agent-identity.sh`). Elsewhere it is a plain relay for the AWS metadata
  service (`AWS_EC2_METADATA_SERVICE_ENDPOINT`). AgentBox adds no metadata firewall to nested workloads.
- **DNS.** A box asks Tailscale's resolver, 100.100.100.100, then Cloudflare's, 1.1.1.1. On a Google Cloud VM
  (`scripts/on-google-vm`) whose `/etc/resolv.conf` names systemd-resolved's stub, 127.0.0.53, and no other
  server, a box asks that resolver instead, on the box network's gateway, so it resolves every name as the host
  does, the tailnet's names included. The launcher writes `/etc/systemd/resolved.conf.d/agentbox-dns.conf`
  (`DNSStubListenerExtra=<gateway>`) with `sudo -n`, restarts systemd-resolved when that file changes or
  systemd-resolved does not listen on the gateway, and starts no box until systemd-resolved listens there on UDP
  and TCP and no other program listens on port 53 at any address but loopback (127.0.0.0/8 or `::1`).
- **Broker route.** A new box on a Google Cloud VM with the metadata relay gets the `metadata` route
  (`AGENT_SECRETS_MACHINE_IDENTITY` and `AGENT_SECRETS_MACHINE_AUDIENCE`) from this machine's route file:
  `~/.config/agent-secrets/env.local` when it exists, else `/etc/profile.d/agent-secrets.sh`, which
  machine provisioning writes and which only a login shell reads (`agent-secrets/machine-route.sh`).
  A session there can trade the relay's identity at the secrets broker. A box gets no route if the host has
  no route, a route of another kind, or no metadata relay. The host's sign-in client never goes into a box.
  A running box keeps the environment it started with. A box enrolled under its omp session's id keeps the
  route too: the broker holds that session's name for the person whose machine login enrolled the box, and
  admits the machine identity's trade under it when the trade proves the key that enrollment holds, the
  key in the box's key dir, which the Envoy plugin's client proves (cybermonklabs/legion#10711). So such a
  box's Envoy connection depends on that enrollment being live and on Dispatch not holding the person: if
  the enrollment lapses, the box drops out of Envoy at its next token renewal until it is enrolled again,
  which the box's launcher does while it runs. A launcher that adopts a box enrolled through the
  `ALREADY_ENROLLED` fallback finds no host `enrollment-session` record and does not enroll it again, so
  that box stays out of Envoy after its lease lapses until it is moved into a new box. The plugin's client
  waits up to 20 s (`AGENT_SECRETS_ENROLL_WAIT`) while the launcher's `enrollment.pending` is fresh for the
  key and the enrollment, then tries again at its next call, so `agentbox` writes that marker before it
  starts the box. A box whose key dir holds neither its enrollment (`key.pem` beside a non-empty
  `enrollment`) nor a fresh `enrollment.pending` (no broker identity, a failed first enrollment, a launcher
  that died while enrolling) takes no other identity: `scripts/agent-secrets-session` starts its omp with
  `AGENT_SECRETS_URL` and the route unset and `NATS_AUTH=broker`, so Envoy refuses to connect, and starts no
  pod helper. The box image carries this checkout's `scripts/agent-secrets-session` in place of the pod
  image's own copy (`agentbox/Dockerfile`), so both copies a box's omp runs through decide the same way.
- **Envoy.** The host API is relayed into the box. `ENVOY_MACHINE_ID` is the physical host's short name,
  not the container name. Profile connection settings still come from `envoy.json` without launcher overrides.
  See [the access audit](access-audit.md) for the restriction history and authorization.
- **Sandbox namespaces.** A setuid network-namespace sandbox runs in a box. A sandbox that needs another user
  namespace with its own `/proc` cannot run under this Sysbox version. Such tests report their skips.

A change to the box's cache environment or mounts takes effect at the next re-box. On a healthy
container, `agentbox restart` relaunches omp in place with its existing environment and mounts.
