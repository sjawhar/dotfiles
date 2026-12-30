#!/usr/bin/env bash
set -euo pipefail

repo=cybermonklabs/legion
roles=packages/daemon/internal/prompts/roles
mechanics=$(dirname "${BASH_SOURCE[0]}")/../assets/interactive.md

die() {
  echo "role prompt unavailable: $*" >&2
  exit 1
}

fetch_part() {
  local out code body
  out=$(mktemp)
  code=$(curl -sS -o "$out" -w '%{http_code}' "$1") || { rm -f "$out"; die "$1 (curl: $code)"; }
  if [ "$code" = 404 ] && [ "${2:-}" = layout-probe ]; then
    rm -f "$out"
    return 44
  fi
  [ "$code" = 200 ] || { rm -f "$out"; die "$1 (HTTP $code)"; }
  [ -s "$out" ] || { rm -f "$out"; die "$1 (HTTP 200, empty body)"; }
  body=$(cat "$out") || { rm -f "$out"; die "$1 (could not read response body)"; }
  rm -f "$out" || die "$1 (could not remove response file)"
  [[ $body =~ [^[:space:]] ]] || die "$1 (HTTP 200, blank body)"
  printf '%s\n' "$body"
}

cut_role() {
  awk '
    $0 == "## Working with Legion" { heads++; cut = 1; next }
    cut { next }
    { out = out $0 "\n"; if ($0 ~ /[^[:space:]]/) text = 1 }
    END {
      if (heads != 1) { print "the role file holds " heads + 0 " \"## Working with Legion\" headings, not 1" > "/dev/stderr"; exit 1 }
      if (!text) { print "the role file holds no text above \"## Working with Legion\"" > "/dev/stderr"; exit 1 }
      printf "%s", out
    }' || die "the role file does not cut as this script reads it"
}

for_approve() {
  awk '
    BEGIN {
      n = split("review_on_github task_by_command", names, " ")
      keep["review_on_github"] = "approve"; drop["review_on_github"] = "comment"
      keep["task_by_command"] = "yes"; drop["task_by_command"] = "no"
    }
    /<!--.*<!--/ {
      print "the brief still holds <!-- (more than one opener on line " NR ")" > "/dev/stderr"
      bad = 1
      next
    }
    {
      for (i = 1; i <= n; i++) {
        name = names[i]
        if (!index($0, "<!-- " name ":")) continue
        if (sub(" <!-- " name ": " keep[name] " -->$", "")) { out = out $0 "\n"; next }
        if ($0 ~ " <!-- " name ": " drop[name] " -->$") next
        print "a " name " marker names neither " keep[name] " nor " drop[name] ": " $0 > "/dev/stderr"
        bad = 1
        next
      }
      out = out $0 "\n"
    }
    END {
      if (bad) exit 1
      if (index(out, "<!--")) { print "the brief still holds <!--" > "/dev/stderr"; exit 1 }
      printf "%s", out
    }' || die "the brief does not read as this script reads it"
}

case ${1:-} in
  --cut)
    [ $# = 2 ] || die "usage: brief-parts.sh --cut FILE"
    cut_role <"$2" | for_approve
    exit 0
    ;;
  --approve)
    [ $# = 2 ] || die "usage: brief-parts.sh --approve FILE"
    for_approve <"$2"
    exit 0
    ;;
esac

[ $# = 1 ] || [ $# = 2 ] || die "usage: brief-parts.sh implement|acceptance|review|research [COMMIT]"
case $1 in
  implement) role=implementer ;;
  acceptance) role=tester ;;
  review) role=reviewer ;;
  research) role='' ;;
  *) die "no purpose $1: implement, acceptance, review or research" ;;
esac

if [ $# = 2 ]; then
  sha=$2
else
  sha=$(git ls-remote "https://github.com/$repo" refs/heads/main | awk 'NR == 1 { print $1 }') ||
    die "git ls-remote of $repo failed"
fi
[[ $sha =~ ^[0-9a-f]{40}$ ]] || die "no full commit of $repo: '$sha'"
raw=https://raw.githubusercontent.com/$repo/$sha/$roles

part() {
  local text
  text=$("$@")
  parts+=("$text")
}

parts=()
if common=$(fetch_part "$raw/core/common.md" layout-probe); then
  parts+=("$common")
  if [ -n "$role" ]; then part fetch_part "$raw/core/$role.md"; fi
else
  [ "$?" -eq 44 ] || exit 1
  part fetch_part "$raw/common.md"
  if [ -n "$role" ]; then
    whole=$(fetch_part "$raw/$role.md")
    part cut_role <<<"$whole"
  fi
fi
join() {
  local first=1 text
  for text in "${parts[@]}"; do
    [ $first = 1 ] || printf '\n\n'
    printf '%s' "$text"
    first=0
  done
  printf '\n'
}

brief=$(join | for_approve)
[[ -f $mechanics && -r $mechanics ]] || die "$mechanics is missing or unreadable"
mechanics_text=$(for_approve <"$mechanics")
[[ $mechanics_text =~ [^[:space:]] ]] || die "$mechanics has no text for approve"
echo "brief parts from $repo at $sha" >&2
printf '%s\n\n%s\n' "$brief" "$mechanics_text"
