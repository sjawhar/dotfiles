# Phase 2: check-in

Read this in Phase 2, before you send the check-in.

1. Send this to each titled live session `envoy_sessions` lists on this machine (not subagents: their parent answers for them):

   ```
   Disk cleanup check-in. I am inventorying every workspace/worktree/checkout on this box and
   deleting what no live session needs. I will not touch any directory a live session reports as
   in use. Please do not delete anything yourself; just answer.
   Envoy shows your cwd as: <dir>
   1. Your cwd (confirm/correct) plus any other checkout/dir you or your subagents use right now.
   2. Dirs you created that are done and safe to delete (merged, PR closed, scratch). Paths.
   3. Other dead weight you know of (eval logs, docker images/containers you own, caches).
   "cwd only: <path>" is a complete answer. Silence after 20 min = cwd only.
   ```

2. Drain replies with `envoy_inbox` (one reply arrives per turn) into three lists: live (protected), released (the owner gave the path up), holds (a human said to keep it). A live claim beats someone else's release; an explicit hold beats everything. A late reply still counts: re-read the lists before each removal.
3. Find the Legion daemon paths. Read the registry file itself: `legion legions` reads the registry under the shell's `XDG_STATE_HOME` (or home), and a shell that resolves to another, empty registry (a pane run as a separate user, a scratch state directory) shows none while a daemon runs: plain `legion legions` prints nothing and `legion legions --json` prints `[]`.

   ```bash
   (set -eo pipefail; r=~/.local/state/legion/legions.json; [ -e "$r" ] || exit 0
    jq -nr 'input | if type == "array" then .[] else error("registry is not a list") end | .stateDir // error("entry without stateDir")' "$r"
    jq -r '.[] | .configPath // error("entry without configPath")' "$r" | while IFS= read -r c; do git -C "$(dirname "$c")" rev-parse --show-toplevel; done)
   ```

   Exit 0 with no output means no daemon registered. A nonzero exit means you do not know a daemon's paths: report the error and remove nothing until you know them. Protect the registry directory `~/.local/state/legion/` and every path printed: each `stateDir` holds live issues' workspaces, and the daemon reads more of its config checkout than the one file.
