# omp

- Extension tests: `bun test omp/extensions/__tests__/`. `session-env.test.ts` reads the `@sjawhar/pi-envoy` release `omp/plugins/package.json` pins from `omp/plugins/node_modules`; in a clone without it, run `bun install --frozen-lockfile` in `omp/plugins` first (the extension-tests workflow fetches only that release).
- Test a condition rule with `omp ttsr test` (`omp ttsr --help`). A rule scoped to `tool:bash` matches nothing unless the test names `--tool bash`.
- A new extension loads only once `installers/omp.sh` links its entry file, and a pull does not run that installer: after the change merges, run `bash installers/omp.sh` on each machine.
- `omp/agents/` holds omp's agent definitions and `plugins/sjawhar/agents/` holds Claude Code's, under the same names: a change to one does not reach the other.
- A key never goes in a committed file, in a session's environment, or on an MCP server's command line, where any user on the machine can read it. `omp/mcp.<context>.json` starts a server that needs a key through `agent-secrets` or `secrets`, which put the key in that server's environment.
- A plugin pin (`package.json`, `bun.lock` or `omp-plugins.lock.json` in `omp/plugins/`) changes only by a commit. Edit `~/.dotfiles` in place, as the root `AGENTS.md` says: change the pin, install, then `jj commit` those files by name and run `scripts/dotfiles-publish`. Never leave a rewritten pin uncommitted: a plain `bun install` or `bun add` in a machine's `~/.dotfiles` rewrites the pins, and on 2026-11-03 such a rewrite, never committed, stopped `scripts/dotfiles-follow` from moving that checkout.
- Bun writes a `github:` dependency into `bun.lock` by a 7-character sha. Two objects in sjawhar/knives start with `30abc12`, the short sha of `v7.9.1`, so GitHub answered 404 for it and an install with an empty cache failed. Each install that saves the lock writes the short sha back: put the full sha of the pinned tag back before the commit (`git ls-remote https://github.com/sjawhar/knives.git refs/tags/<tag>` prints it), and check the lock with `bun install --frozen-lockfile` and an empty `BUN_INSTALL_CACHE_DIR`. The omp-plugins-install workflow runs that check on each change to the pin.
- A pin bump redoes each patch in `omp/plugins/patches/` (`bun patch <name>`, then `bun patch --commit node_modules/<name>`): Bun only warns about a patch whose key no longer matches, installs the package unpatched and exits 0. Drop a patch only once the pinned version carries its fix.

## Where MCP servers and skills load

- `config.<context>.yml` lists the skills to hide, and `mcp.<context>.json` supplies the default servers for that context. A context's two files are in this directory, or in the private overlay's `omp/` (`~/.dotfiles/.secrets/dotfiles/omp/`) for a work context; `shims/omp` reads both places. Keep the shared ignored skills in sync in every context's settings file; Oh My Pi replaces lists rather than merging them. A profile that wrote or edited its own `mcp.json` keeps that file; delete it to use the context's defaults again.

Where this file and the code disagree, the code is right: follow the code and correct this file.
