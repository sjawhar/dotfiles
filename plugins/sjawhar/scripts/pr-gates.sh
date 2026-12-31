#!/usr/bin/env bash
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

  lines=$(gh api "repos/$repo/issues/$n/comments" --paginate \
    --jq '.[] | [.created_at, (.id | tostring), (.body | split("\n") | .[0]),
                 (.body | split("\n") | .[1:] | map(select(test("\\S"))) | .[0] // "")]
              | @tsv' 2>/dev/null) || {
    printf '%-7s %-9s %-14s %s\n' "#$n" "$short" "$mergeable" "(comments unreadable)"; continue; }
  lines=$(sort -s -t $'\t' -k1,1 -k2,2n <<<"$lines")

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
    $3 ~ /^\**Verdict:\**[[:space:]]*(MERGE|APPROVE|clean|DOES NOT BLOCK)/ {
      if (strict && !at_head($3)) next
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
    match(line = tolower($3), /^\**simplify( record|:\**[[:space:]]*(applied [0-9]+ changes|no change)) at [0-9a-f]{7,40}([^[:alnum:]_]|$)/) && (!strict || at_head(substr(substr(line, 1, RLENGTH), index(line, " at ") + 4))) { simp = "yes" }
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

if [ -n "$red_prs" ]; then
  echo
  echo "CHANGES(r): read the verdicts in time order to see whose each one is:"
  for n in $red_prs; do
    printf '  gh api repos/%s/issues/%s/comments --paginate --jq %s\n' \
      "$repo" "$n" "'.[] | select(.body | split(\"\\n\")[0] | test(\"Verdict:\")) | \"\\(.created_at) \\(.id) \\(.body | split(\"\\n\") | map(select(test(\"\\\\S\")))[0:2] | join(\" | \") | .[0:160])\"'"
  done
fi
