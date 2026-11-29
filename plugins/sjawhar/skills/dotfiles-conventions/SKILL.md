---
name: dotfiles-conventions
description: "Use when you create, move or wire a file or directory in ~/.dotfiles (shim, script, installer, tool pin, config, symlink, skill, plugin), would link into vendor/ or a checkout or install from a local path, upgrade a tool it pins, or change a tool Sami operates (his skills, omp, dispatch, knives)."
---

# Dotfiles conventions

A session that works outside `~/.dotfiles` does not have its guides loaded.

1. Read `~/.dotfiles/AGENTS.md` whole, then the guide of each directory you will change (its `AGENTS.md`, where it has one). Before you add a file, read the files beside it and match them in name form (extension or none), header comment, shebang, file mode and layout. A configuration directory holds configuration only: no executable and no `bin/`. A tool's binary comes from its `mise.toml` pin, never one placed in `bin/` by hand. Where those files differ from each other, follow the directory's guide; where it says nothing, follow the one committed most recently (`git log -1 --format=%cs -- <file>`).
2. When you change a skill in `plugins/sjawhar/skills/`, read `plugins/AGENTS.md` too.
3. Beyond the root guide's symlink rule, a committed symlink never points into `plugins/` from elsewhere in the repository: copy the file, or point the consumer at the source directory. Commit no value that differs per machine (a checkout path, a machine's own model routing) and no manifest of such values: an installer makes the value on each machine, or a gitignored local file holds it.
4. When you change a launcher, give each session the same environment from every launcher, as the root guide's "Conventions" says; `scripts/agent-session` says which Dispatch, Envoy and machine-identity settings a launcher sets, and which it leaves to each profile's `envoy.json`. A launcher also sets or clears no provider key: a key lives in the profile's machine-local file (`installers/omp.sh`, `shims/omp` and `scripts/cld` name them).
5. Publish only when your task is about these files: Sami asked for the change, or the issue you were assigned is a change to them. Commit only your own paths, by name (`git commit -- <your paths>` in a git clone), never `git commit -a` or a commit with no paths: that publishes another session's edit under your message. A topic, the root guide's unit of a commit, is one change with one reason: a message that needs two reasons covers two topics. Then publish as the root guide's "Publishing a change" says.
6. Leave an edit made on the way to other work uncommitted in the working copy, and name each file in your report.
7. When Sami says he is editing the checkout, leave all your edits uncommitted and name them.
8. When you change a tool Sami operates himself (his skills, dotfiles, omp, dispatch, knives), tell him what each change will do, then what it did: he uses it while you change it. Upgrade a pinned tool as the root guide's "Conventions" says.
9. A fork release is a release of one of Sami's GitHub forks that build from a `sami` branch (his `jj` and `oh-my-pi`). The fork's own build workflow, not a person, tags it. `mise.toml` pins one such release's exact version, as it pins every tool.
