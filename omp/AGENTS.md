# omp

- Extension tests: `bun test omp/extensions/__tests__/`. `session-env.test.ts` reads the `@sjawhar/pi-envoy` release `omp/plugins/package.json` pins from `omp/plugins/node_modules`; in a clone without it, run `bun install --frozen-lockfile` in `omp/plugins` first (the extension-tests workflow fetches only that release).
- Test a condition rule with `omp ttsr test` (`omp ttsr --help`). A rule scoped to `tool:bash` matches nothing unless the test names `--tool bash`.
- A new extension loads only once `installers/omp.sh` links its entry file, and a pull does not run that installer: after the change merges, run `bash installers/omp.sh` on each machine.
- `omp/agents/` holds omp's agent definitions and `plugins/sjawhar/agents/` holds Claude Code's, under the same names: a change to one does not reach the other.
- A key never goes in a committed file, in a session's environment, or on an MCP server's command line, where any user on the machine can read it. `omp/mcp.json` starts a server that needs a key through `agent-secrets` or `secrets`, which put the key in that server's environment.
- A plugin pin (`package.json`, `bun.lock` or `omp-plugins.lock.json` in `omp/plugins/`) changes only by a commit. Edit `~/.dotfiles` in place, as the root `AGENTS.md` says: change the pin, install, then `jj commit` those files by name and run `scripts/dotfiles-publish`. Never leave a rewritten pin uncommitted: a plain `bun install` or `bun add` in a machine's `~/.dotfiles` rewrites the pins, and on 2026-11-03 such a rewrite, never committed, stopped `scripts/dotfiles-follow` from moving that checkout.
- A pin bump redoes each patch in `omp/plugins/patches/` (`bun patch <name>`, then `bun patch --commit node_modules/<name>`): Bun only warns about a patch whose key no longer matches, installs the package unpatched and exits 0. Drop a patch only once the pinned version carries its fix.
- A dev box configured for SQL uses `$XDG_RUNTIME_DIR/omp-session-sql/dsn`. A launch regenerates a missing connection file or refuses; it does not switch to file storage. An unnamed resume checks every local session in its working directory's bucket: the host adopts idle file-only sessions, then refuses if any conflicts or live file-only sessions remain. Use `omp --resume <id>` to select a different session. New sessions do not adopt old transcripts. If a resume inside an agentbox needs adoption, run the host command in the refusal. Use `OMP_SESSION_SQL_DSN_FILE="$XDG_RUNTIME_DIR/omp-session-sql/dsn" ~/.dotfiles/scripts/omp-session-adopt.py all --dry-run` on the host for a read-only report. Keep `omp-session-sql-sweep.timer` disabled.

## Where MCP servers and skills load

- `omp/scopes.yml`'s header says how an entry scopes an MCP server or a skill, and `shims/omp`'s comment "Where each MCP server and skill loads" says what each launch builds from it. A profile that wrote its own `mcp.json`, or changed the built one, keeps that file and gets no more scoping; delete the file to go back.
- Only the installed `~/.dotfiles` checkout or its live bind in an agentbox refreshes shared omp rules, profile mirrors, MCP configuration and skill overlays. A launch from any other checkout writes those files to a private configuration root and prints its path.

Where this file and the code disagree, the code is right: follow the code and correct this file.
