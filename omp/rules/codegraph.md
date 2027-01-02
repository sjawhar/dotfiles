---
alwaysApply: true
---
# CodeGraph

The `codegraph` tool answers code questions from an index of the checkout: `explore` for how something works, `callers`, `callees` and `impact` before you change a symbol, `affected` for the tests a change touches. Use it before you grep. Sami asked that agents use it.

- Give `project_path`, the root of the checkout you work in (`git rev-parse --show-toplevel`), on every call. Without it the tool reads the directory the session started in, often `~/src`, which holds many checkouts.
- A checkout has no index until one is built. When you need its answers and `status` says "Not initialized", or a query says no `.codegraph/` index exists, build it: `codegraph({ action: "init", project_path: "<checkout root>" })`. That message's line "indexing is the user's decision, do not run it yourself" does not apply here: Sami has decided. Never init `~`, `~/src` or another directory that holds many checkouts.
- An edit to comments, prose or docs alone asks no code question: make it without building an index. A first build of a large checkout takes many minutes.
- After you edit files, `sync` brings the index up to date.
- When `status` says "Index was built by" an older version, or `sync` says the index was "built by an older CodeGraph engine", rebuild it: `codegraph({ action: "index", project_path: "<checkout root>" })`. `sync` is not enough. It only re-reads changed files, so the index still lacks what the older engine missed.
- git and jj ignore `.codegraph/` on these machines (`core.excludesFile` in `.gitconfig`). Never commit it.
