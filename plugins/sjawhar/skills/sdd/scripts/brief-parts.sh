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

keep_lines() {
  awk -v cut="${1:-}" '
    BEGIN {
      keep[" <!-- review_on_github: approve -->"] = 1; drop[" <!-- review_on_github: comment -->"] = 1
      keep[" <!-- task_by_command: no -->"] = 1; drop[" <!-- task_by_command: yes -->"] = 1
      heading = "## Working with Legion"
    }
    function ends(line, suffix,   n, k) {
      n = length(line); k = length(suffix)
      return n >= k && index(substr(line, n - k + 1), suffix) == 1
    }
    {
      text = $0
      for (s in drop) if (ends($0, s)) next
      for (s in keep) if (ends($0, s)) text = substr($0, 1, length($0) - length(s))
      if (cut && length(text) == length(heading) && index(text, heading) == 1) { heads++; past = 1; next }
      if (past) next
      out = out text "\n"
      if (stray == "" && index(text, "<!--")) stray = text
    }
    END {
      if (cut && heads != 1) { print "the role file holds " heads + 0 " \"## Working with Legion\" headings, not 1" > "/dev/stderr"; exit 1 }
      if (stray != "") { print "the brief still holds <!--: " stray > "/dev/stderr"; exit 1 }
      printf "%s", out
    }' || die "the brief does not read as this script reads it"
}

case ${1:-} in
  --cut)
    [ $# = 2 ] || die "usage: brief-parts.sh --cut FILE"
    text=$(keep_lines cut <"$2"; echo .)
    text=${text%.}
    [[ $text =~ [^[:space:]] ]] || die "the role file holds no text above \"## Working with Legion\""
    printf '%s' "$text"
    exit 0
    ;;
  --approve)
    [ $# = 2 ] || die "usage: brief-parts.sh --approve FILE"
    keep_lines <"$2"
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
  text=$(keep_lines "${3:-}" <<<"$2")
  [[ $text =~ [^[:space:]] ]] || die "$1 has no text for approve"
  parts+=("$text")
}

parts=()
if common=$(fetch_part "$raw/core/common.md" layout-probe); then
  part "$raw/core/common.md" "$common"
  if [ -n "$role" ]; then
    role_text=$(fetch_part "$raw/core/$role.md")
    part "$raw/core/$role.md" "$role_text"
  fi
else
  [ "$?" -eq 44 ] || exit 1
  common=$(fetch_part "$raw/common.md")
  part "$raw/common.md" "$common"
  if [ -n "$role" ]; then
    role_text=$(fetch_part "$raw/$role.md")
    part "$raw/$role.md" "$role_text" cut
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

brief=$(join)
[[ -f $mechanics && -r $mechanics ]] || die "$mechanics is missing or unreadable"
mechanics_text=$(keep_lines <"$mechanics")
[[ $mechanics_text =~ [^[:space:]] ]] || die "$mechanics has no text for approve"
echo "brief parts from $repo at $sha" >&2
printf '%s\n\n%s\n' "$brief" "$mechanics_text"
