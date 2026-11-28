# sami-devbox: provision and drill (dispatch://INFRA-993, cutover step 2)

sami-devbox is the Google Cloud VM (us-west4-a, `c4-highmem-288-lssd`) that replaces sami-rocqperf
and sami-leanperf. agent-infra declares it (`bootstrap/samidevbox.go`) and its outside responder
(`monitoring/responder.go`); these files make it a machine a session can move to, and prove it.
Step 2 runs with no session on the machine. It never copies session data (step 3) and never
moves a session (step 5).

| File | Runs where | What |
| --- | --- | --- |
| `devbox/gce-disks`, `gce-disks.service`, `gce-disks-ready.conf` | sami-devbox, root, every boot | local-SSD RAID 0 at `/mnt/scratch` with a 256 GiB swap file; state disk at `/mnt/nvme`; cold disk at `/mnt/durable`; `/home`, `/theorem`, `/theorem-ext4` and `/theorem-xfs` bound from `/mnt/nvme/<name>`; Docker, containerd and Sysbox data on the state disk; `/tmp` and `/var/tmp` bound from the scratch at boot only ("The boot disk holds the OS only"). Ordered before `user@1000`, ssh, Docker. |
| `devbox/gce-host.sh` | sami-devbox, sudo, once | packages, the disk units, journald's cap (`devbox/journald-cap.conf`), rsyslog's size-bounded rotation with logrotate run hourly (`devbox/logrotate-rsyslog`, `devbox/logrotate-hourly.conf`), the per-user pipe buffer soft limit at 262144 pages (`devbox/sysctl-pipes.conf`, as `/etc/sysctl.d/90-pipe-user-pages.conf`), Docker (`installers/docker.sh`: docker-ce and docker-ce-cli pinned at 29.9.3, dockerd's live-restore on, conntrack's TCP TIME_WAIT at 15 s from `devbox/sysctl-conntrack.conf`), Sysbox (`installers/sysbox.sh`), Tailscale (`installers/tailscale.sh`), linger, sysstat |
| `devbox/sami-devbox-provision` | sami-rocqperf, or sami-devbox itself for every step but vm and host (there it runs each step locally, with no SSH, copies no secret file and skips speed) | the whole provisioning run, step by step (its header lists the steps) |
| `devbox/sami-devbox-model-routes` | sami-devbox, by `sami-devbox-provision` step install | declares the gateway's GPT-6.1 Sol (and Flex) as `model-gateway-openai/openai/<id>` and `model-gateway/openai/<id>`; points the cross-family astra, astra-api and gpt-api agents at `model-gateway-openai/openai/gpt-6.1-sol`; leaves slow, deep and sami-proxy to `omp/config.yml`'s Codex models (its header says why); edits only its own `omp/models.local.yml` and `omp/config.local.yml` |
| `devbox/sami-devbox-check` | sami-devbox | A2, and the disks half of A5; `--mark-ready` writes `/mnt/nvme/sami/cutover/target-ready`, which `agentbox move --to sami-devbox` requires; the login-file walk (about 80 min) runs only with `--mark-ready` or alone with `--logins`, and a default run says it skipped it |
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
- For the az check of A2: agent-infra #1146 (the `agent-azure` identity) applied, and its client
  id in `~/.config/agent-azure/client-id` on sami-devbox.

## The run

```sh
~/.dotfiles/devbox/sami-devbox-provision   # on sami-rocqperf; --from or --only a later step also on sami-devbox
~/.dotfiles/devbox/sami-devbox-drill restart
~/.dotfiles/devbox/sami-devbox-drill silence
```

`--from STEP` resumes the provisioning run at a step; every step can run again. Two steps need a
person:

- `host`: Sami signs in at the login URL `tailscale up` prints.

- `broker`: `agent-secrets-login` prints a code that Sami types at Dispatch's
  `/credentials/machine` page. Until then the machine has no GitHub App token, so the first
  `install.sh` pass (step `tools`) stops at `installers/omp.sh`, whose private marketplaces clone
  through that token. The `install` step runs `install.sh` again after the login.

The drill's `silence` suspends the CronJob itself: dev-sjawhar@ may get and patch
`cronjobs/box-monitor` in namespace `box-monitor` and nothing else there (agent-infra
cluster-grants, theorem-labs/agent-infra#1418). Check it with the plain form,
`kubectl auth can-i patch cronjobs/box-monitor -n box-monitor`; the `cronjobs.batch/<name>` form
answers yes for any name. The drill puts a Datadog downtime on the monitor first, so its alert
does not post to `#fleet-alerts`, and resumes the CronJob after 35 minutes. Run it as
`sami-devbox-drill silence --handle @slack-Theorem-fleet-alerts`: the notification proof is a
twin monitor whose title starts with `DRILL`, which posts there for real. A pass needs the
twin's Alert, its Datadog event (status error, `_dd.has_notification` true), and its post in
the channel. Before agent-infra #1464 a silent responder showed No Data, not Alert, and paged
nobody (the drills of 2026-11-02 17:37Z and 19:16Z). The drill runs as the box's account, so it
stops working once the box's clients act as dev-box@theorem-agent-infra
(`installers/agent-identity.sh`), which holds no patch on `cronjobs/box-monitor`.

## The account its clients act as

The VM runs as `dev-sjawhar@theorem-agent-infra` until its account changes, which Google allows
only while the VM is stopped. The metadata relay (`scripts/agentbox-gce-metadata-relay`) lets every
client act as `dev-box@theorem-agent-infra` before that, with no stop: while
`~/.config/agent-identity/account` names `dev-box@`, the relay answers every token, identity-token
and email request as `dev-box@`, minted through IAM Credentials on the VM's own token. Without
that file the relay passes everything through, so nothing changes until the switch.

- The switch: `bash ~/.dotfiles/installers/agent-identity.sh dev-box@theorem-agent-infra.iam.gserviceaccount.com`.
  It writes the file, runs the host's relay (`devbox/agent-identity-relay.service`, 127.0.0.1:8170),
  restarts the box relay `agentbox-imds`, points the host's units, shells (`.bashrc`) and tmux at the
  host's relay, and runs `installers/gcloud-box.sh` and `installers/gcloud-boxid.sh` again, so the
  configuration `box` names `dev-box@`. Each running unit, shell and session keeps its old
  environment until it restarts.
- The revert: the same command with `dev-sjawhar@theorem-agent-infra.iam.gserviceaccount.com`.
- The switch refuses, and changes nothing, while the relay cannot mint `dev-box@`'s token: until
  `dev-sjawhar@` holds Token Creator on `dev-box@`, its message names IAM Credentials' refusal. A run
  that fails later puts the previous switch back.
- Before the switch, `sami-devbox-check` fails every line that names the box's account, and `infra-applier closed`.

## The secret files (step 2's copy)

`sami-devbox-provision`'s `SECRET_FILES` lists them, each with why. From sami-rocqperf they go
over Tailscale SSH, never into a repository; run on sami-devbox itself, step secrets copies
nothing, since they are already there. No person's login is among them: the Google, Azure and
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

The public-text leak check that `shims/gh` requires comes from a tag `leak-check-vN` of
theorem-labs/agent-infra's `leak-check/`, installed as that tag's `leak-check/INSTALL.md` says.
`devbox/leak-check-tag.env` names the tag, its commit and the sha256 of the four files this machine
holds. The `leakcheck` step reads them with `git show` from the agent-infra clone of the machine it
runs on (`$AGENT_INFRA`, default `~/src/agent-infra`), checks their sha256, requires that the
shared path already holds them, installs them in
`~/.local/share/public-leak-check` here, points this machine's pointer at it, and appends its
TAKEN, INSTALLED and RELEASED lines to the live install record; `agentbox/mounts` gives boxes that
directory. `sami-devbox-check` compares the four files with the sha256 in
`devbox/leak-check-tag.env` on every run and FAILs when they differ; then run
`sami-devbox-provision --only leakcheck`. To install a new tag, change `devbox/leak-check-tag.env`
as its header says, then run that step.

## A2: each check, its command, what passes

Host half (`sami-devbox-check`, on sami-devbox as sami):

| Check | Command | Passes when |
| --- | --- | --- |
| host | `hostname -s`, `id -u` | `sami-devbox`, `1000` |
| tailnet | `tailscale status --self --json` | HostName `sami-devbox`, no tags, owner `sami@theorem.dev` |
| metadata account | `service-accounts/default/email` from `$GCE_METADATA_HOST`, the host's relay (`installers/agent-identity.sh`) | `dev-box@theorem-agent-infra.iam.gserviceaccount.com`; before the switch the relay passes the VM's own account through, and this line fails |
| attached account | the same path from `169.254.169.254` itself | a note: `dev-sjawhar@` until the VM's account changes at a stop |
| infra-applier closed | the box's token, on curl's stdin, to `testIamPermissions` on `infra-applier@theorem-agent-infra` for `iam.serviceAccounts.getAccessToken` (the box half runs these four lines too) | no permission in the answer, and no error |
| no envoy secrets | `kubectl --context gke_theorem-agent-infra_us-west1_dispatch -n envoy auth can-i get secrets` | `no` |
| no envoy exec | `kubectl … -n envoy auth can-i create pods/exec` | `no` |
| sessions | `theorem-session list --all` (installed by `installers/theorem-session.sh`; a bare `list` shows only the caller's own agents) | exit 0 |
| no credential file | `~/.config/gcloud/box_credential_config.json`, `$GOOGLE_APPLICATION_CREDENTIALS` | neither exists |
| disks | `findmnt`, `stat`, `/proc/swaps` | `/mnt/nvme` = `google-state` xfs, `/mnt/durable` = `google-cold` xfs, `/home`, `/theorem`, `/theorem-ext4`, `/theorem-xfs` = `/mnt/nvme/<name>`, `/mnt/scratch` on `/dev/md*`, swap `/mnt/scratch/swapfile`; `/tmp`, `/var/tmp` = `/mnt/scratch/tmp`, `/mnt/scratch/var-tmp` (a WAIT until the next planned reset) |
| nofile | `systemctl show tailscaled ssh -p LimitNOFILESoft -p ExecMainStartTimestamp`; `stat` of each `60-nofile.conf` | both units `65536`, and each started after its drop-in (tailscaled: a WAIT until it restarts, at the next planned reset). Not `/proc/<tailscaled>/limits`: Go raises its own soft limit to the hard one and gives its children the one it started with |
| root disk (`--root` runs only this) | `df /`; `sudo timeout 120 du -x /` | `/` uses at most 40 GiB; no directory on it outside `/usr`, `/var/lib/apt`, `/var/cache/apt`, `/boot`, `/snap`, `/var/lib/snapd`, `/opt`, `/var/log` holds over 1 GiB of its own; `/var/log` at most 4 GiB: journald's 2 GiB, rsyslog's rotated copy (under about 1 GiB, `devbox/logrotate-rsyslog`) and sysstat |
| no login files | one walk of each of `/`, `/mnt/nvme`, `/mnt/durable`, `/mnt/scratch` (`sudo find -xdev`, the four at once, each walk's time a note) for these names, `credentials.db` under a `gcloud` directory and `azureProfile.json`, which does not enter `node_modules`, `_opam`, `.lake`, `_build`, `site-packages`, Go's module and build caches, `.git/objects`, or Docker's, containerd's and Sysbox's data directories (`LOGIN_PRUNE` says why); each file judged by what it holds (`LOGIN_JUDGE_PY`) | no `application_default_credentials.json` or `box_credential_config.json` with a `refresh_token` or `private_key`, no `credentialed_accounts.db`, no `.config/gh/hosts.yml` with a GitHub token, no `credentials.db` row of type `authorized_user`, no `legacy_credentials` unless every file in it is a keyless `external_account` `adc.json` or a `.boto` that only names one, and no file that could not be read. A keyless `external_account` (moves carry sessions' own gcloud directories holding dev-sjawhar@'s) and a file with no credential at all (Go tests leave thousands) are notes. The spec's A2 names the files by name alone; dispatch://INFRA-993 and dispatch://INFRA-5287 record the change |
| no Azure login | every `azureProfile.json` (from the walk above; it and the two rows above run only with `--mark-ready`, or alone with `--logins`) | no subscription whose user type is `user` |
| mise pins | `mise ls --missing` (`sami-devbox-check --pins` adds the box half's `knives --version` line; `dotfiles-follow` runs it after each fast-forward) | nothing missing |
| openai routes | `yq` of `~/.dotfiles/omp/config.local.yml` (`task.agentModelOverrides.astra`, `["astra-api"]`, `["gpt-api"]`, `modelRoles.slow`, `.deep`, `task.agentModelOverrides["sami-proxy"]`) and of `~/.omp/agent/models.yml` | astra, astra-api and gpt-api each name `model-gateway-openai/openai/gpt-6.1-sol:xhigh`, and slow, deep and sami-proxy are unset (they take `omp/config.yml`'s Codex models); model-gateway declares 2 or more `openai/` models |
| GitHub, plain shell | `git ls-remote https://github.com/theorem-labs/{machcsl-riscv,oss-verify-proofs-internal} HEAD` with no agent marker and no routing include, as `agentbox move --to` runs over ssh | a sha for each (the App's token, through `installers/gh-app-host.sh`) |
| N6 clone on the state disk | `stat -c %d` of `~/src/oss-verify-proofs-internal` and `/mnt/nvme` | one device |
| N6 farm, host | the box half's N6 lines below, run on the host | as below |

Box half (`agentbox new --dir /mnt/nvme/sami/cutover --dir /mnt/nvme/sami/boxid -- sami-devbox-check --in-box`):

| Check | Command | Passes when |
| --- | --- | --- |
| metadata account | as on the host, from the box relay | dev-box@ |
| Google Cloud | `gcloud auth list --filter=status:ACTIVE`; tokeninfo of `gcloud auth print-access-token` | both name dev-box@ |
| build pool | on the MultiKueue manager: `kubectl --context gke_theorem-agent-infra_us-central1_theorem-multikueue -n builds auth can-i create jobs`, with the context that `gcloud container clusters get-credentials theorem-multikueue --region us-central1 --project theorem-agent-infra` writes (`installers/gcloud-sdk.sh` runs it) | `yes`: the manager gives dev-box@ the Job verbs it holds in `builds` on dispatch (agent-infra `cluster-grants/managersubmit.go`, `managerSubmitGrants`) |
| grade pool | on the MultiKueue manager: `kubectl --context gke_theorem-agent-infra_us-central1_theorem-multikueue -n grade auth can-i create jobs`, with the context that `gcloud container clusters get-credentials theorem-multikueue --region us-central1 --project theorem-agent-infra` writes (`installers/gcloud-sdk.sh` runs it) | `yes`: the manager's RoleBinding `submit` of `grade` names dev-box@ (agent-infra `grade/testdata/manager-grade.yaml`). On `grade-us-west1` dev-box@ may create no grade Job: a Legion pod submits them there as `grade-submit@` (the move census of INFRA-1433, row U15) |
| boxid paths | `CLOUDSDK_CONFIG=/mnt/nvme/sami/boxid/gcloud-box gcloud auth print-access-token` to tokeninfo; `kubectl --kubeconfig /mnt/nvme/sami/boxid/infra-kubeconfig --context gke_theorem-agent-infra_us-central1_theorem-multikueue -n builds auth can-i create jobs`, on the MultiKueue manager, with the context that `gcloud container clusters get-credentials theorem-multikueue --region us-central1 --project theorem-agent-infra` writes (`installers/gcloud-sdk.sh` runs it into `~/.kube/config`, and `installers/gcloud-boxid.sh` copies it from there, beside dispatch's, the current one; the paths sami-rocqperf's scripts name) | dev-box@; `yes`: the manager gives dev-box@ the Job verbs it holds in `builds` on dispatch (agent-infra `cluster-grants/managersubmit.go`, `managerSubmitGrants`) |
| secrets broker | `$AGENT_SECRETS_KEY_DIR/enrollment`; `https://secrets.tail12ec1c.ts.net/healthz` | an enrollment id; 200 |
| secrets, agent tier | `secrets CERAMIC_API_KEY -- …` | a non-empty value |
| Envoy | `envoy ps --json`; tcp `envoy-hub.tail12ec1c.ts.net:4222` | answers; connects |
| Dispatch | `dispatch read --issue INFRA-993` | `Title: sami-devbox…` |
| MLflow | `http://mlflow.tail12ec1c.ts.net/health` | `OK` |
| model gateway | the `email` of `scripts/gateway-token`'s output; `/v1/models` with it | dev-box@; 200 |
| openai through the gateway | `omp -p "say ok" --model @slow`, and `--model model-gateway-openai/openai/gpt-6.1-sol:xhigh` (the cross-family agents' route) | each answers `ok` (a fail prints `Use /login` or an HTTP 4xx) |
| Azure | `az-reader account show` (an Azure read, as the Azure `legion-reader`; agent-azure no longer signs in from this box, census row D10) | user type `servicePrincipal` |
| GitHub | the same two `git ls-remote` with the box's routing include | a sha for each |
| N6 repository | `git -C ~/src/oss-verify-proofs-internal rev-parse --is-shallow-repository`, `config remote.origin.promisor`, `extensions.partialclone`; `git archive HEAD \| tar -t \| head -100` | `false`, unset, unset; 100 entries |
| N6 signers | for each of `build-io-signer@` and `ossv-runs-signer@`: `gcloud auth print-access-token --impersonate-service-account=<sa>`; `gcloud iam service-accounts sign-blob --iam-account=<sa>` | `build-io-signer@`: a token and a signature, through dev-box@'s Token Creator on that one account (the exception of census row U23). `ossv-runs-signer@`: both refused (`PERMISSION_DENIED`), since the farm's pods sign its URLs (U05). A failure that is not a refusal fails the line |
| N6 buckets | `gcloud storage cat -r 0-63` of one object under the newest `out/ossv/` prefix of `gs://theorem-build-io`; `gcloud storage ls gs://theorem-ossv-runs/out/ossv/` | bytes from the first; the second refused (403), since the farm's pods write it (U05) |
| N6 farm namespace | on the MultiKueue manager: `kubectl --context gke_theorem-agent-infra_us-central1_theorem-multikueue -n builds-ossv auth can-i create jobs`, with the context that `gcloud container clusters get-credentials theorem-multikueue --region us-central1 --project theorem-agent-infra` writes (`installers/gcloud-sdk.sh` runs it) | `yes`: the manager gives dev-box@ the Job verbs it holds in `builds-ossv` on dispatch (agent-infra `cluster-grants/managersubmit.go`, `managerSubmitGrants`) |
| N6 release asset | `gh release download --repo theorem-labs/oss-verify-proofs-internal <newest published tag> -p <its smallest asset>` through `shims/gh` as an agent call | the asset's size |
| N6 disk-gate | `disk-gate status`; `disk-gate reserve 1 <name>`, `status`, `release <name>` | a floor of at least 2.25% of `/mnt/nvme` (369 GiB of 16,383); granted, listed, released |
| N6 box paths (box only) | `findmnt --target` of `/mnt/nvme/sami/ossv-n6` and `~/.cache/ossv-n6-runs` | each a bind from the host (`scripts/agentbox`, `agentbox/mounts`) |
| host sshd (box only) | `ssh -o BatchMode=yes sami-devbox true` | exit 0: the key `installers/agentbox-host-ssh.sh` makes (`~/.ssh/sami-devbox`, accepted only from the agentbox network) and `~/.ssh/known_hosts.sami-devbox`. A WAIT while `agentbox/mounts` does not name `.ssh/sami-devbox`, `.ssh/sami-devbox.pub` and `.ssh/known_hosts.sami-devbox` |

## A5 and A6 (the drill)

| Check | How | Passes when |
| --- | --- | --- |
| A5 | a marker on `/home`, `/mnt/nvme`, `/mnt/durable` and `/mnt/scratch`; `gcloud compute instances stop`; the responder starts the VM | the three markers are unchanged, the scratch one is gone, `/mnt/scratch` is on the RAID, the swap file is on, `gce-disks.service` is active and `user@1000` started after it |
| A6, start | seconds from TERMINATED to the next status | at most 600 |
| A6, silence | the CronJob suspended 35 minutes | the monitor `Box-monitor silent for sami-devbox` goes to Alert, and back to OK after the resume |

## The boot disk holds the OS only

The 500 GiB boot disk holds the OS and nothing that grows with work (spec "Shape and disks";
sami-rocqperf's root filled up). `devbox/gce-disks` makes each bind below at every boot, before
`user@1000`, ssh and Docker start. A2's "root disk" line (`sami-devbox-check --root`) FAILs when
something grows on `/` again.

| Path | Bound from | In effect |
| --- | --- | --- |
| `/home` | `/mnt/nvme/home` | since provisioning |
| `/var/lib/docker`, `/var/lib/containerd`, `/var/lib/sysbox` | `/mnt/nvme/<name>` | since provisioning |
| `/theorem`, `/theorem-ext4`, `/theorem-xfs` | `/mnt/nvme/<name>` | since 2026-11-03 17:21Z |
| `/tmp`, `/var/tmp` | `/mnt/scratch/tmp`, `/mnt/scratch/var-tmp` (mode 1777) | from the next planned reset |

journald stays in `/var/log/journal`, at most 2 GiB, and keeps 50 GiB of `/` free
(`devbox/journald-cap.conf`, installed by `devbox/gce-host.sh`). rsyslog's text copy of the same
records rotates daily, and at logrotate's hourly run once a file is over 200 MiB, with 20
compressed rotations kept (`devbox/logrotate-rsyslog`, `devbox/logrotate-hourly.conf`): under
1 GiB, about a week at the volume of 2026-11-22.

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
disk-fill-watch's 50 GiB floor on `/` covers them, A2 shows a WAIT line for each, and a
`systemctl restart gce-disks` (gce-host.sh runs one) leaves them as they are and says so.

At that boot:

- `systemd-tmpfiles-setup` empties the boot disk's `/tmp`, as at every boot now. What a session
  keeps in `/tmp` is lost at a reset with or without the bind: before the reset, copy what must
  stay to `/mnt/nvme/<user>/`.
- `gce-disks` empties `/mnt/scratch/tmp`, the same cleanup for the new `/tmp`, and removes earlier
  boots' `systemd-private-*` directories from `/mnt/scratch/var-tmp`. It moves each entry of the
  boot disk's `/var/tmp` that the scratch one does not have (except `systemd-private-*`), so
  `/var/tmp` keeps its files across the reset as before. Then it binds both and runs
  `systemd-tmpfiles --create --boot` for them (the X11 directories).
- The units that started before `gce-disks` (systemd-resolved, chrony) keep their PrivateTmp
  directories on the boot disk until the next boot.
- A stop of the VM empties both, with the rest of `/mnt/scratch`.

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

Every session on sami-devbox runs in an agent box (spec R2). `scripts/agent-new` boxes by default
on a Google VM; run each line on sami-devbox, or after `ssh sami@sami-devbox` from another machine:

```sh
agent-new --repo <repo> --name <N> @<brief>   # start: worktree ~/src/<repo>-<N>, a box, tmux window agents:<N>
tmux capture-pane -p -t agents:<N>; agentbox ls; envoy ps | grep '<repo>-<N>'   # see
tmux kill-window -t agents:<N>; agent-workspace rm ~/src/<repo>-<N>   # stop: the box closes, its knives claims go; then the tree
```

The brief must be where the box sees it (`~/src`, `/mnt/durable/sami`) or in a directory of its own,
which the box gets as a `--dir`. The worktree is a host directory, so it keeps its work after the box
closes; `agent-workspace rm` refuses a tree with unpushed work.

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
(start it with the same name and caps); no new unit. `monitor.sh` samples every minute:

- a disk floor (rocqperf `/` 18 GiB, `/mnt/nvme` 84 GB; sami-devbox `/` 50 GiB, `/mnt/nvme`
  400 GiB, `/mnt/scratch` 500 GiB, `/mnt/durable` 200 GiB) freezes the `/mnt/nvme` and home
  unit; a sami-devbox floor also freezes the `/mnt/durable` unit;
- `nvme0n2` await over 20 ms or `%util` over 80 for 2 samples freezes the `/mnt/durable` unit
  (thaw after 2 samples under): on 2026-11-03 03:40Z a lane's cache there held the disk at 100%;
- the read wait of the disks in `nv_devs` (md127's members for `/mnt/nvme/sami`, `nvme0n1` for
  home) over 20 ms for 2 samples freezes the other unit (thaw after 2 samples under);
- io some avg60 over 95 for 5 minutes stops the `/mnt/durable` unit, over 50 the other;
- `HOLD` in the copy directory (any text, a reason) pauses every new shard.

### The /mnt/durable route: the Azure snapshot

Reading `/mnt/durable` through its live disk held lanes' I/O for hours. The first pass came from
an incremental snapshot instead (the INFRA lead's, with a 72-hour read SAS in a 0600 file; never
on a command line, in the environment or a log). On sami-devbox:

1. `snapshot-ranges.py` lists the page blob's valid ranges (8 GiB windows, `NextMarker` followed,
   a 5xx window split smaller); `snapshot-download.sh` fetches only those, 64 ranged GETs at
   once, each to a temporary file checked for its exact length **before** it is written into the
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
  runs as `cgroup-guard.sh run -- CMD`, once at the top of its cgroup. The guard keeps the
  cgroup's slab under 1 GiB (~800k inodes) while CMD runs and drains it to under 256 MiB when CMD
  ends, by itself or on INT/TERM. `snapshot-copy.sh copy` and `pull-unit.sh start` do this. A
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
