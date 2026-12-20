# Step 10: pushing and opening

## One line of work, one PR

- Look for this session's PR first: `git branch -vv`, `gh pr view`, `gh pr list --author @me`. Fold same-line work in with a push, then `gh pr edit`. No sibling one-off PRs.
- Use `gh-stack` only for dependent work that lands as one reviewed unit. Keep an unmerged base to what the PRs above it need, hand it to `landing-a-pr` as soon as its own proof and review pass, without waiting for the PRs above it, and split off what does not need it.
- Size the PR before review: split where each piece can be verified alone. Ship the pieces in dependency order and rebase the rest onto each merged one. A slice no caller reaches yet may merge alone, if you ran the production path and it still behaves as before.
- Fix correctness findings before merge.
- With no PR yet:

  ```bash
  git checkout -b <name> && git push -u origin <name>
  gh pr create --head <name>   # always --head; closing keywords for the issues it resolves
  gh pr list --head <name>     # read the URL here, not from the create output
  ```

- Where the repository's CI skips a draft and you will still push before the PR is ready, add `--draft`. Run `gh pr ready <N>` once, when step 4's proof and the review pass.
- From a jj workspace git's HEAD is detached, so `gh pr create` needs `--head <bookmark>`.
- In a box or worktree that is not your shell's own, use `gh -R <owner>/<repo>`. Never export `GIT_DIR` or `GIT_WORK_TREE`.

## Which checks

For a change that edits only comments or prose, push at once and let CI check it. This excludes directive comments such as `//go:build`, `//go:embed`, `//go:generate`, `# type: ignore`, and shebangs; doc comments that tests run, such as Go `// Output:` lines, Rust doc examples and Python doctests; any edit to a generated file; and any change to code, config, or test data. In a merge, the change is what you resolved by hand: code that git merged on its own does not count. Run none of the checks CI runs on the push (test, vet, lint, build) first, even though one looks cheap: CI runs them, and for such an edit a local run only delays the push. Run a check CI does not run before the push, such as `check_skill.py` on an edited skill. Cite the PR's CI run at the head as its `## Verification` evidence.

For other changes, run the CI workflow's own commands for what the change reaches, outside the agent shell (below), within your machine's limits. Skip the full matrix, deploys and image builds. Name in `## Verification` each reached test this machine cannot run; the PR's CI run at the head is its result.

For other changes, until the PR is approved, run the tests the change reaches before each push. Push only on a pass; cite it.

Push once per round (the whole change, or one review's or red run's fixes), never per fix or only to see CI.

- **The tests the change reaches:** the lint, format and typecheck commands the workflow runs on the changed paths, the tests of each changed file, its callers' tests, and tests that list or count members (registries, inventories) that an addition, deletion, move or shared-factory argument touches. Search for a sibling entry and the old module name to find them. Where the build tool selects tests (Bazel), run its test of the targets the change reaches. When every render or import reads the changed config or helper, run the whole package once. Add browser or e2e suites for a frontend.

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
- After red CI, run the whole suite this way with `--no-fail-fast` before you push a fix, unless it is a comment-or-prose-only change as defined above.

## Labels

- Never pass `--label` to `gh pr create`: a label at creation fires `opened` and `labeled` together and runs each `labeled` workflow twice.
- Do not add labels that CI applies itself. Add a needed label only after the head's checks settle.
