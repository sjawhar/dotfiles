#!/usr/bin/env bash
# Report which merge gates each PR has, so a missing gate is found before a
# packet rather than by the merge queue.
#
# The six gates (see plugins/sjawhar/skills/running-the-merge-queue/SKILL.md, "Check every gate"):
#   1 reviewer  2 thermonuclear-deep-review  3 thermonuclear-code-quality
#   4 acceptance (tester)  5 simplify record  6 queue's own gate (not ours)
#
# Each gate posts a PR comment whose FIRST LINE is its verdict and the head it
# judged. Where the base branch's rules keep an approval across a push
# (scripts/pr-stale-rule says stale=no), a review verdict and a simplify record
# count at any head of the PR. Where they make an approval stale on a push
# (stale=yes, or unknown when the rules could not be read), they count only when
# their line names the current head, and GitHub's reviewDecision must not be
# REVIEW_REQUIRED or CHANGES_REQUESTED. An acceptance result counts only when its
# line names the current head, because tests run at the commit that merges.
#
# Reviewer, deep review and code quality all write "Verdict: <word> at <sha>",
# and nothing in a comment reliably says which of them posted it: some name
# their gate on the next line, many do not ("Delta since ...", "Carried from
# [this gate's verdict ...]", three identical lines at one head), and every gate
# posts as the same bot. So the three review gates share one column, a count.
#
# Columns:
#   VERDICTS  n/3, where n is the number of green verdict lines (MERGE, APPROVE,
#             clean, DOES NOT BLOCK) that come after the last red verdict line
#             (CHANGES, FAIL, BLOCKS, REJECT), by comment time. A red line
#             voids every green line before it, since any of them may be the
#             same gate's: a gate that posts MERGE and then CHANGES is not
#             counted.
#             A red line is WITHDRAWN, and voids nothing, when a later green
#             line links its comment (`#issuecomment-<id>`) on the
#             first non-empty line after the verdict line, where a gate says
#             what it re-judges: "Updates the reviewer verdict at df5fe814
#             (...#issuecomment-7595061464)" (lattice#117), "This supersedes my
#             [CHANGES at 5a9f7e62](...)" (lattice#115). Only that line counts:
#             lattice#25's deep review linked code quality's CHANGES lower in
#             its body, and that CHANGES stood.
#             The cost: a gate that posts CHANGES and then its own MERGE without
#             that link (a body-only round) voids the other gates' earlier
#             greens too, so n reads low; the tail prints the verdicts in time
#             order. n counts lines, not gates: one gate posting three greens
#             reads 3/3, a gate whose MERGE, CHANGES and withdrawing MERGE all
#             stand counts twice, and n above 3 means some gate
#             posted twice. Other verdict words count neither way.
#   ACPT      the LATEST "Acceptance: PASS|FAIL at <sha>" at the head: `yes`
#             for PASS, `FAIL` for FAIL, `NO` for none.
#   SIMP      `yes` when a "Simplify record at <sha>" line is on the PR (at the
#             head where STALE is not `no`). A line such as "Simplify did not
#             run" is no record.
#   STALE     the base's rule on stale approvals: `no`, `yes` or `unknown`.
#   MISSING   `reviews` when n < 3, `CHANGES(r)` for r red verdict lines that
#             no green withdrew, `acceptance` when ACPT is not `yes`,
#             `simplify`, and `github:<reviewDecision>` where STALE is not `no`
#             and GitHub's reviewDecision is REVIEW_REQUIRED or CHANGES_REQUESTED.
#
# A rejection in a review BODY is invisible here: this script reads issue
# comments only. ~/.dotfiles/scripts/pr-gate answers a different question, and
# the two are complementary rather than duplicates:
#   * this script: WHICH of the SDD gates have judged the PR.
#   * pr-gate: is the LATEST verdict green across both surfaces, and are the
#     review threads resolved. It reads review bodies as well as issue comments,
#     knows more verdict spellings (HOLD, BLOCK, ACCEPT, MERGE-WITH-NITS and
#     others), and lists unresolved threads with their severity.
# Run both before a packet.
#
# Usage:
#   pr-gates.sh                     # every open PR authored by the current user
#   pr-gates.sh 1611 1612 1620      # named PRs
#   REPO=owner/name pr-gates.sh     # another repo (default sjawhar/legion,
#                                   # whatever directory it runs in; the repo
#                                   # it read goes to stderr)
set -euo pipefail

repo=${REPO:-sjawhar/legion}
echo "pr-gates.sh: repo $repo" >&2
here=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")
stale_rule="$here/../../../scripts/pr-stale-rule"
[ -x "$stale_rule" ] || stale_rule=$(command -v pr-stale-rule || echo pr-stale-rule)
declare -A stale_of=()

prs=("$@")
if [ ${#prs[@]} -eq 0 ]; then
  mapfile -t prs < <(gh pr list -R "$repo" --author @me --state open --limit 100 --json number --jq '.[].number')
fi

if [ ${#prs[@]} -eq 0 ]; then
  echo "no open PRs"
  exit 0
fi

printf '%-7s %-9s %-14s %-8s %-4s %-4s %-7s  %s\n' \
  PR HEAD MERGEABLE VERDICTS ACPT SIMP STALE MISSING

# PRs with red verdicts; the tail prints their command.
red_prs=""

for n in "${prs[@]}"; do
  meta=$(gh pr view "$n" -R "$repo" --json headRefOid,mergeable,mergeStateStatus,baseRefName,reviewDecision 2>/dev/null) || {
    printf '%-7s %s\n' "#$n" "(unreadable)"; continue; }
  head=$(jq -r .headRefOid <<<"$meta")
  short=${head:0:8}
  mergeable=$(jq -r '.mergeable + "/" + .mergeStateStatus' <<<"$meta")
  base=$(jq -r .baseRefName <<<"$meta"); rd=$(jq -r '.reviewDecision // ""' <<<"$meta")
  if [ -z "${stale_of[$base]+x}" ]; then
    sl=$("$stale_rule" "$repo" "$base" 2>/dev/null) || sl=$'unknown\tpr-stale-rule did not run'
    stale_of[$base]=${sl%%$'\t'*}
    case "${stale_of[$base]}" in no|yes) ;; *) stale_of[$base]=unknown;; esac
    echo "pr-gates.sh: base $base: stale=${stale_of[$base]} (${sl#*$'\t'})" >&2
  fi
  stale=${stale_of[$base]}; strict=0; [ "$stale" = no ] || strict=1

  # One record per comment, oldest first: time, id, first line, and the first
  # non-empty line after it. The API lists comments by ascending id; the sort
  # keeps that order within a second.
  lines=$(gh api "repos/$repo/issues/$n/comments" --paginate \
    --jq '.[] | [.created_at, (.id | tostring), (.body | split("\n") | .[0]),
                 (.body | split("\n") | .[1:] | map(select(test("\\S"))) | .[0] // "")]
              | @tsv' 2>/dev/null) || {
    printf '%-7s %-9s %-14s %s\n' "#$n" "$short" "$mergeable" "(comments unreadable)"; continue; }
  lines=$(sort -s -t $'\t' -k1,1 -k2,2n <<<"$lines")

  # A line that must be at the head is matched by PREFIX: any hex run of 7 to 40
  # characters on the first line counts when the head starts with it, since
  # verdict and result lines name the short head ("Acceptance: PASS at
  # b9891193"). A line naming an ANCESTOR of the head reads as absent. An
  # acceptance line must always be at the head; a verdict or simplify line only
  # where STALE is not `no`. A bold line (`**Verdict: ...`) is admitted, since
  # reviewers emit both.
  read -r green red acpt simp < <(awk -F '\t' -v head="$head" -v strict="$strict" '
    function at_head(s,    tok) {
      while (match(s, /[0-9a-f]{7,40}/)) {
        tok = substr(s, RSTART, RLENGTH)
        if (index(head, tok) == 1) return 1
        s = substr(s, RSTART + RLENGTH)
      }
      return 0
    }
    BEGIN { acpt = simp = "NO" }
    $3 ~ /^\**Acceptance:/ && !at_head($3) { next }
    strict && !at_head($3) { next }
    $3 ~ /^\**Verdict:\**[[:space:]]*(MERGE|APPROVE|clean|DOES NOT BLOCK)/ {
      kind[++k] = "G"
      # Each comment this green links on its second line is withdrawn by it.
      s = $4
      while (match(s, /issuecomment-[0-9]+/)) {
        withdrawn_by[substr(s, RSTART + 13, RLENGTH - 13)] = k
        s = substr(s, RSTART + RLENGTH)
      }
      next
    }
    $3 ~ /^\**Verdict:\**[[:space:]]*(CHANGES|FAIL|BLOCKS|REJECT)/ { kind[++k] = "R"; id[k] = $2; next }
    $3 ~ /^\**Acceptance:\**[[:space:]]*PASS/ { acpt = "yes"; next }
    $3 ~ /^\**Acceptance:\**[[:space:]]*FAIL/ { acpt = "FAIL"; next }
    tolower($3) ~ /^\**simplify record/ { simp = "yes" }
    END {
      green = red = 0
      for (i = 1; i <= k; i++) {
        if (kind[i] == "G") green++
        else if (!(id[i] in withdrawn_by) || withdrawn_by[id[i]] < i) { red++; green = 0 }
      }
      print green, red, acpt, simp
    }
  ' <<<"$lines")

  missing=""
  [ "$green" -lt 3 ] && missing+="reviews "
  [ "$red" -gt 0 ] && { missing+="CHANGES($red) "; red_prs+=" $n"; }
  [ "$acpt" = yes ] || missing+="acceptance "
  [ "$simp" = yes ] || missing+="simplify "
  if [ "$strict" = 1 ]; then case "$rd" in CHANGES_REQUESTED|REVIEW_REQUIRED) missing+="github:$rd ";; esac; fi
  [ -z "$missing" ] && missing="-"

  printf '%-7s %-9s %-14s %-8s %-4s %-4s %-7s  %s\n' \
    "#$n" "$short" "$mergeable" "$green/3" "$acpt" "$simp" "$stale" "$missing"
done

# A red that no green withdrew may still be superseded by the same gate's later
# green that did not link it, and the greens it voided may be other gates'.
# Print the command that settles it: every verdict comment in time order,
# with its first two non-empty lines, where a gate that names itself does so.
if [ -n "$red_prs" ]; then
  echo
  echo "CHANGES(r): read the verdicts in time order to see whose each one is:"
  for n in $red_prs; do
    printf '  gh api repos/%s/issues/%s/comments --paginate --jq %s\n' \
      "$repo" "$n" "'.[] | select(.body | split(\"\\n\")[0] | test(\"Verdict:\")) | \"\\(.created_at) \\(.id) \\(.body | split(\"\\n\") | map(select(test(\"\\\\S\")))[0:2] | join(\" | \") | .[0:160])\"'"
  done
fi
