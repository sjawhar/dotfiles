# Step 10: pushing and opening

## One line of work, one PR

- One line of work gets one PR. A defect you hit while doing it is part of it: fix it in this PR without asking.
- Look for this session's PR first: `git branch -vv`, `gh pr view`, `gh pr list --author @me`. Fold same-line work in with a push, then `gh pr edit`. No sibling one-off PRs.
- Before every push to an open PR that a session opened outside a daemon workflow, as its owner or publishing delegate, disable auto-merge in that push's turn, dequeue if queued, then freshly confirm the expected head, auto-merge off and no queue entry, using the GraphQL query in "Reviewed-head auto-merge" in SKILL.md. Failed or unread state stops the push. Daemon-owned PRs follow their role's procedure. A first push with no PR needs none of these commands.
- Use `gh-stack` only for dependent work that lands as one reviewed unit. Keep an unmerged base to what the PRs above it need, hand it to `landing-a-pr` as soon as its own proof and review pass, without waiting for the PRs above it, and split off what does not need it.
- Size the PR before review: split where each piece can be verified alone. Ship the pieces in dependency order and rebase the rest onto each merged one. A slice no caller reaches yet may merge alone, if you ran the production path and it still behaves as before.
- Fix correctness findings before merge. Push once per review round.
- With no PR yet:

  ```bash
  git checkout -b <name> && git push -u origin <name>
  gh pr create --head <name>   # always --head; closing keywords for the issues it resolves
  gh pr list --head <name>     # read the URL here, not from the create output
  ```

- From a jj workspace git's HEAD is detached, so `gh pr create` needs `--head <bookmark>`.
- In a box or worktree that is not your shell's own, use `gh -R <owner>/<repo>`. Never export `GIT_DIR` or `GIT_WORK_TREE`.

## Which checks

- Before every push, run the fast local checks outside your agent shell's environment. Push only when they pass, and cite the output lines.
- Run the fast steps of the CI workflow that gates the changed paths: lint, type, package-local unit lanes. Add browser or e2e suites for a frontend. Skip the full matrix, deploys and image builds.
- Scope: the changed packages and every test file that imports a changed module:

  ```bash
  grep -rl '<module names>' tests | xargs pytest -q
  ```

- A skipped CI lane is a gap only when it skips because it is broken.

## Outside the agent shell

```bash
env -i HOME="$HOME" USER="$USER" PATH="$PATH" \
  CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}" RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}" \
  <command>
```

- omp exports variables a CI runner does not have. `env -u <VARIABLE> <command>` reproduces a failure that one of them hides.
- Anything that touches AWS or Bedrock: add `AWS_EC2_METADATA_DISABLED=true`, or the devbox instance role signs the calls.
- After red CI, run the whole suite this way with `--no-fail-fast` before you push a fix.

## Labels

- Never pass `--label` to `gh pr create`: a label at creation fires `opened` and `labeled` together and runs each `labeled` workflow twice.
- Do not add labels that CI applies itself. Add a needed label only after the head's checks settle.
