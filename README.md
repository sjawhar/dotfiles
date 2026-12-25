# Dotfiles

Read [AGENTS.md](AGENTS.md) before changing these files.

## Machine-local agent settings

Export private values such as `BUILD_SERVICE_ENDPOINT` in
`${XDG_CONFIG_HOME:-$HOME/.config}/agent-session/env` on the host, not in this
repository. Use the endpoint from the private build service's client config.
Both `scripts/agent-session` and `scripts/agentbox` read this file for new
sessions. Keep it owned by the launcher user and not writable by other users.

## Leak check

Every `git push`, and every push jj runs, goes through the shared public leak
check as a pre-push hook (`public-leak-check.gitconfig`, which `.gitconfig`
includes; Git 2.54 or later runs it), and every `gh` call but Git's credential
requests goes through it first (`scripts/public-text-gate`, from `shims/gh`).
The check refuses a credential, a customer's name or private code in what a
push adds or a `gh` call posts to a repository that is not private or internal,
and a credential in any `gh` call.
When the check cannot finish, the push or call goes ahead with one line on
stderr, `LEAK CHECK DID NOT FINISH: …`, and a record in
`${XDG_STATE_HOME:-$HOME/.local/state}/public-leak-check/misses.jsonl`: only a
finding refuses. A push says so too when no check is installed; a `gh` call on
such a machine runs with nothing printed.

The check is `$PUBLIC_LEAK_CHECK`, else `public-leak-check.sh` on PATH, else
the path written in `${XDG_CONFIG_HOME:-$HOME/.config}/public-leak-check/path`.
`devbox/leak-check-install` (step `leakcheck` of `devbox/sami-devbox-provision`)
installs the tag `devbox/leak-check-tag.env` pins and writes that path.

## omp session store

On a dev box configured for PostgreSQL, a resume without a target imports idle
file-only sessions from the workspace from the last 14 days. A resume with an
explicit target (`omp --resume <id-or-prefix>`) imports only that tree, of any age.
If the named session already has a stored copy, each local transcript must be
an exact byte prefix of its stored counterpart or match a verified digest for that path.
This lets omp use the stored copy after it rewrites or shortens a transcript
without ignoring local-only edits. The launcher ignores `local/`, `btw-history/`,
`annotation-drafts/` and `url-search/` and allows stored children with no local
counterpart. It refuses missing SQL counterparts and noncontiguous stored
parts even for unchanged local files.
A standalone full session ID is checked as a hint when no explicit target is
given, even if it is prompt text.
If an ID or prefix matches more than one local transcript, use the exact path.

Implicit resume has two limits:

- If the newest file-only session still has a writer, `--continue` or
  `autoResume` can start a new session ID. The old session keeps running.
  After it exits, use `omp --resume <id-or-prefix>` to resume its conversation.
- If the only prior session is a file older than 14 days, bare `-c` starts a
  new ID. The old transcript stays on disk. Use `omp --resume <id-or-prefix>`
  to import and resume it.

Use `--resume` to select an ID. `--continue <full-id>` can also select a
session. `--continue=<id>` does not select it: omp ignores the attached value,
even though the launcher can use it to import or check the local transcript.

If tmux cannot identify the session for a saved unnamed resume that it would
otherwise replay, it restores only the shell. Run `omp --resume <id-or-prefix>`
when you have the session ID.

To import an idle local transcript explicitly, run this on the host:

```sh
OMP_SESSION_SQL_DSN_FILE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/omp-session-sql/dsn" \
  ~/.dotfiles/scripts/omp-session-adopt.py adopt '<id-or-transcript-path>'
```

The import never overwrites a stored row. It prepares the transcript in a
temporary file with no directory entry before opening the database transaction.
After verification and commit, the importer records each file's size,
modification time, and SHA-256 digest in a private file under
`~/.omp/session-adoptions-v1/`. At resume, it checks the local bytes against
the set of verified digests for that path, not just their timestamps.
A successful byte-prefix check adds the current digest to the set without
discarding earlier verified digests. The record contains no transcript text.

If SQL already rewrote local bytes that have no verified digest, stop the session
and use `record-audited` on the host. It reads each SQL transcript's base content
and ordered parts and requires every local entry ID and header session ID to be
present. A rewritten entry body is allowed. The command refuses and names any ID
found only in a local transcript.

```sh
OMP_SESSION_SQL_DSN_FILE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/omp-session-sql/dsn" \
  ~/.dotfiles/scripts/omp-session-adopt.py record-audited '<root-transcript-path>' \
  --audited-digests '<audit-digests.json>'
```

The JSON object must map each local transcript path (including the root),
relative to the directory containing the root transcript, to its SHA-256
digest. These digests guard against changes between the audit and recording;
they do not substitute for the SQL audit. The command refuses missing or
invalid SQL counterparts. It adds the audited digests to the same set,
without changing SQL or the local transcripts. If the launcher cannot save
an additional digest, it logs the reason without refusing an otherwise
matching byte-prefix check. It waits at most five seconds for the record lock.

The launcher announces the host liveness checks and gives them one shared,
load-scaled deadline of 60 to 300 seconds. The checks and importer share a
systemd user scope with `CPUWeight=1000`; if it cannot start after two attempts,
both run without it. The omp session does not inherit the scope.
Transient database read errors are retried. If preparation still fails, the
launcher does not start the session and prints a retry command with the launch
arguments and session configuration settings.
If the import reports a database lock timeout, retry after the competing
transaction ends.

## Laptop

After setup, use `ssh oryx` for a terminal on oryx. The browser asks for a
Google sign-in about once a day. Use `ssh oryx-ssm` when Cloudflare is down; run
`aws login --profile personal` first if AWS says the sign-in expired. When
forward to oryx seems broken, run `systemctl --user status forward-oryx` or
`systemctl --user restart forward-oryx`. Forward to oryx needs nothing else
from you.

Before these commands, this laptop already has `cloudflared` and
`~/.ssh/config` linked from earlier runs. A new laptop gets both from
`bash ~/.dotfiles/laptop/install.sh`, which runs command 4.

| Command | What it prints when it works |
| --- | --- |
| `~/.dotfiles/scripts/dotfiles-sync local` | `== local`, then `<hostname> on <commit>`, then `tools: <command> passed in <directory>` lines |
| `ssh oryx true` | When the Cloudflare Access sign-in has lapsed (it lasts 24 hours), it prints the sign-in URL on the terminal and opens it in Brave, which holds your CyberMonk login; sign in there. ssh uses the 1Password key when 1Password's SSH agent has one turned on, otherwise the YubiKey key `~/.ssh/id_ed25519_sk_oryx_sami` with one touch (and that key's passphrase, if you set one). Then it prints nothing and returns to the prompt with exit 0. If it still says `Permission denied (publickey)`, paste to an agent the output of the command under the table, which names only the public keys ssh offered. If it says `Too many authentication failures`, 1Password offered too many keys before the YubiKey key: turn off in 1Password's SSH agent the keys that are not for oryx, and run it again. |
| `ssh -t oryx '~/.local/bin/oryx-edge-cutover'` | Touch the YubiKey when asked. The run ends with `oryx-edge-cutover: complete`, followed by the line `oryx-edge-cutover: log <path>`, which names its log file. |
| `bash ~/.dotfiles/installers/forward.sh daemon` | One `forward.sh daemon: oryx: <step>: <what it did>` line per step. Its last line is `forward.sh daemon: oryx: connected: forward-oryx is running`. |
| `ssh oryx-ssm true` | It prints nothing from `true` and exits 0. The Session Manager ProxyCommand can print its own lines. |

If `ssh oryx true` says `Permission denied (publickey)`, run this and paste its
output to an agent:

```bash
ssh -v oryx true 2>&1 | grep -E 'Offering|Server accepts|denied'
```

To rotate the service token, run `bash ~/.dotfiles/installers/forward.sh daemon`
again.

## SSH to oryx

`laptop/ssh-config` says how `ssh oryx` reaches oryx and which keys it offers;
`forward/forward-oryx.ssh-config` says how `forward-oryx` does. The phone setup
below is a backup for when you are away from the laptop.

## Oryx tunnel ports

`forward/forward-oryx.ssh-config` lists the tunnel's ports and their direction. What forward's own
ports carry:

| Port | Use |
| --- | --- |
| 12800 | URL (`forward open`) |
| 12801 | Callback bridge and `forward port` |
| 12802 | File preview |
| 12803 | Browser relay |
| 12804 | PC/SC for YubiKey use |
| 12805 | Browser grant feed |
| 12806 | Audio |

## Oryx

Run `bash ~/.dotfiles/oryx/install.sh` once on oryx, as `agent`, the sudo user;
its header says what it does.

Oryx has no packaged 1Password CLI, so the installer links oryx's own mise pin
of `op`. The shared `mise.toml` pins no `op`, so the
laptop keeps its packaged `/usr/bin/op`. To roll back, revert, then remove
`~/.config/mise/conf.d/op.toml` on oryx; a revert alone leaves a dangling link
that `mise` skips.

`oryx-tunnel-enrol`, which `bash ~/.dotfiles/installers/forward.sh daemon` runs,
writes the line in `oryx/oryx-tunnel.key-options` in front of the laptop's
tunnel key in `agent`'s `~/.ssh/authorized_keys`. The header of
`oryx/oryx-tunnel.key-options` says what sshd on oryx must also set.

## Phone

The phone is a backup way into oryx, through the same hostname, for when you
are away from the laptop.

Install Termux. Termux includes the bootstrap `curl` command. If `curl` is
unavailable, run `pkg install -y curl`.

```bash
f=$(mktemp) && curl -fsSL https://raw.githubusercontent.com/sjawhar/dotfiles/main/phone/termux-setup -o "$f" && bash "$f"; s=$?; rm -f "$f"; [ "$s" -eq 0 ]
```

The command runs `bash` only after `curl` downloads the complete script. It
prints the public key for the phone. Put the printed public key in `agent`'s
`~/.ssh/authorized_keys` on oryx.
