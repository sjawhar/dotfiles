#!/usr/bin/env bash
# Report which SDD gates each PR has at its CURRENT head, so a missing gate is
# found before a packet rather than by the merge queue.
#
# The six gates (see plugins/sjawhar/skills/sdd/SKILL.md):
#   1 reviewer  2 thermonuclear-deep-review  3 thermonuclear-code-quality
#   4 acceptance (tester)  5 simplify record  6 queue's own gate (not ours)
#
# Each gate posts a PR comment whose FIRST LINE is its verdict and the head it
# judged. A comment counts only when that line names the current head, because
# a verdict at an older head says nothing about the code that would merge.
#
# Reviewer, deep review and code quality all write "Verdict: <word> at <sha>",
# and nothing in a comment reliably says which of them posted it: some name
# their gate on the next line, many do not ("Delta since ...", "Carried from
# [this gate's verdict ...]", three identical lines at one head), and every gate
# posts as the same bot. So the three review gates share one column, a count.
#
# Columns:
#   VERDICTS  n/3, where n is the number of green verdict lines (MERGE, APPROVE,
#             clean, DOES NOT BLOCK) at the head that come after the last red
#             verdict line (CHANGES, FAIL, BLOCKS, REJECT) at the head, by
#             comment time. A red line voids every green line before it, since
#             any of them may be the same gate's: a gate that posts MERGE and
#             then CHANGES at the same head is not counted. The cost: when a
#             gate posts CHANGES and then its own MERGE at the same head (a
#             body-only round), the other gates' earlier greens are voided too,
#             so n reads low; the tail prints the verdicts in time order. n
#             counts lines, not gates: one gate posting three greens reads 3/3,
#             and n above 3 means some gate posted twice. Other verdict words
#             count neither way.
#   ACPT      the LATEST "Acceptance: PASS|FAIL at <sha>" at the head: `yes`
#             for PASS, `FAIL` for FAIL, `NO` for none.
#   SIMP      `yes` when a "Simplify record at <sha>" names the head.
#   MISSING   `reviews` when n < 3, `CHANGES(r)` for r red verdict lines at the
#             head, `acceptance` when ACPT is not `yes`, `simplify`.
#
# A rejection in a review BODY is invisible here: this script reads issue
# comments only. ~/.dotfiles/scripts/pr-gate answers a different question, and
# the two are complementary rather than duplicates:
#   * this script: WHICH of the SDD gates have judged the current head.
#   * pr-gate: is the LATEST verdict green across both surfaces, and are the
#     review threads resolved. It reads review bodies as well as issue comments,
#     knows more verdict spellings (HOLD, BLOCK, ACCEPT, MERGE-WITH-NITS and
#     others), and lists unresolved threads with their severity.
# Run both before a packet.
#
# Usage:
#   pr-gates.sh                     # every open PR authored by the current user
#   pr-gates.sh 1611 1612 1620      # named PRs
#   REPO=owner/name pr-gates.sh     # another repo (default sjawhar/legion)
set -euo pipefail

repo=${REPO:-sjawhar/legion}

prs=("$@")
if [ ${#prs[@]} -eq 0 ]; then
  mapfile -t prs < <(gh pr list -R "$repo" --author @me --state open --limit 100 --json number --jq '.[].number')
fi

if [ ${#prs[@]} -eq 0 ]; then
  echo "no open PRs"
  exit 0
fi

printf '%-7s %-9s %-14s %-8s %-4s %-4s  %s\n' \
  PR HEAD MERGEABLE VERDICTS ACPT SIMP MISSING

# PRs with red verdicts at the head; the tail prints their command.
red_prs=""

for n in "${prs[@]}"; do
  meta=$(gh pr view "$n" -R "$repo" --json headRefOid,mergeable,mergeStateStatus 2>/dev/null) || {
    printf '%-7s %s\n' "#$n" "(unreadable)"; continue; }
  head=$(jq -r .headRefOid <<<"$meta")
  short=${head:0:8}
  mergeable=$(jq -r '.mergeable + "/" + .mergeStateStatus' <<<"$meta")

  # The first line of every comment with its time, oldest first. The API lists
  # comments by ascending id; the stable sort keeps that order within a second.
  lines=$(gh api "repos/$repo/issues/$n/comments" --paginate \
    --jq '.[] | [.created_at, (.body | split("\n")[0])] | @tsv' 2>/dev/null) || {
    printf '%-7s %-9s %-14s %s\n' "#$n" "$short" "$mergeable" "(comments unreadable)"; continue; }
  lines=$(sort -s -t $'\t' -k1,1 <<<"$lines")

  # The head is matched by PREFIX: any hex run of 7 to 40 characters on the line
  # counts when the head starts with it, since verdict lines name the short head
  # ("Verdict: MERGE at b9891193"). A verdict naming an ANCESTOR of the head
  # reads as absent, which is correct. A bold line (`**Verdict: ...`) is
  # admitted, since reviewers emit both.
  read -r green red acpt simp < <(awk -F '\t' -v head="$head" '
    function at_head(s,    tok) {
      while (match(s, /[0-9a-f]{7,40}/)) {
        tok = substr(s, RSTART, RLENGTH)
        if (index(head, tok) == 1) return 1
        s = substr(s, RSTART + RLENGTH)
      }
      return 0
    }
    BEGIN { green = red = 0; acpt = simp = "NO" }
    !at_head($2) { next }
    $2 ~ /^\**Verdict:\**[[:space:]]*(MERGE|APPROVE|clean|DOES NOT BLOCK)/ { green++; next }
    $2 ~ /^\**Verdict:\**[[:space:]]*(CHANGES|FAIL|BLOCKS|REJECT)/ { red++; green = 0; next }
    $2 ~ /^\**Acceptance:\**[[:space:]]*PASS/ { acpt = "yes"; next }
    $2 ~ /^\**Acceptance:\**[[:space:]]*FAIL/ { acpt = "FAIL"; next }
    tolower($2) ~ /^\**simplify/ { simp = "yes" }
    END { print green, red, acpt, simp }
  ' <<<"$lines")

  missing=""
  [ "$green" -lt 3 ] && missing+="reviews "
  [ "$red" -gt 0 ] && { missing+="CHANGES($red) "; red_prs+=" $n"; }
  [ "$acpt" = yes ] || missing+="acceptance "
  [ "$simp" = yes ] || missing+="simplify "
  [ -z "$missing" ] && missing="-"

  printf '%-7s %-9s %-14s %-8s %-4s %-4s  %s\n' \
    "#$n" "$short" "$mergeable" "$green/3" "$acpt" "$simp" "$missing"
done

# A red at the head may already be superseded by the same gate's later green,
# and the greens it voided may be other gates'. Print the command that settles
# it: every comment at the head in time order, with its first two non-empty
# lines, where a gate that names itself does so.
if [ -n "$red_prs" ]; then
  echo
  echo "CHANGES(r): read the verdicts at the head in time order to see whose each one is:"
  for n in $red_prs; do
    head=$(gh pr view "$n" -R "$repo" --json headRefOid --jq .headRefOid 2>/dev/null || true)
    [ -n "$head" ] || continue
    printf '  gh api repos/%s/issues/%s/comments --paginate --jq %s\n' \
      "$repo" "$n" "'.[] | select(.body | split(\"\\n\")[0] | test(\"${head:0:8}\")) | \"\\(.created_at) \\(.id) \\(.body | split(\"\\n\") | map(select(test(\"\\\\S\")))[0:2] | join(\" | \") | .[0:160])\"'"
  done
fi
