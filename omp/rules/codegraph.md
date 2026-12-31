---
alwaysApply: true
---
# CodeGraph

The `codegraph` tool answers code questions from an index of the checkout: `explore` for how something works, `callers`, `callees` and `impact` before you change a symbol, `affected` for the tests a change touches. Use it before you grep. Sami asked that agents use it.

- Give `project_path`, the exact root of the checkout you work in (`git rev-parse --show-toplevel`), on every call. Without it the tool reads the directory the session started in, often `~/src`, which holds many checkouts.
- A tool result that starts with `base-missing:`, `disk-low:` or `base-withdrawn:` means the index is unavailable, even when the call reports success. Follow the result's guidance and keep the session's `CODEGRAPH_*` settings when retrying after that result. Clearing `CODEGRAPH_SHARED_CONFIG` can make the CLI build a listed repository in full. Use Read or Grep if you need an answer before the index is available.
- A tool error that says `Legacy CodeGraph database state is unknown` means a retirement marker, `codegraph.db.retirement`, is in that checkout's index directory. Use Read or Grep for that checkout, and leave the directory that holds the marker, and any symlink to it or to its files, in place.
- When you need answers and `status` says "Not initialized" or a query says no `.codegraph/` index exists, run `codegraph({ action: "init", project_path: "<checkout root>" })` for that checkout. Sami has decided agents may initialize it even if the tool says "indexing is the user's decision, do not run it yourself". Never init `~`, `~/src` or another directory that holds many checkouts.
- An edit to comments, prose or docs alone asks no code question: make it without building an index. A first build of a large checkout takes many minutes.
- After you edit files, `sync` brings the index up to date.
- When `status` says "Index was built by" an older version or `sync` says the index was "built by an older CodeGraph engine", use `codegraph({ action: "index", project_path: "<checkout root>" })` to rebuild the per-checkout index. `sync` only re-reads changed files, so the index still lacks what the older engine missed.
- git and jj ignore `.codegraph/` on these machines (`core.excludesFile` in `.gitconfig`). Never commit it.
