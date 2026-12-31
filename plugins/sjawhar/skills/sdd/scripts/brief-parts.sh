#!/usr/bin/env bash
set -euo pipefail

repo=cybermonklabs/legion
roles=packages/daemon/internal/prompts/roles
here=$(dirname "${BASH_SOURCE[0]}")
mechanics=$here/../assets/interactive.md
reader=$here/role_parts.py

die() {
  echo "role prompt unavailable: $*" >&2
  exit 1
}

command -v uv >/dev/null || die "uv is not installed: this script reads Legion's role files with markdown-it-py, which it runs with uv"

# fetch_part URL [layout-probe]: the response body in $scratch/part. Exit 44 is a 404 for the probe.
fetch_part() {
  local out=$scratch/part code
  code=$(curl -sS -o "$out" -w '%{http_code}' "$1") || die "$1 (curl: $code)"
  if [ "$code" = 404 ] && [ "${2:-}" = layout-probe ]; then
    return 44
  fi
  [ "$code" = 200 ] || die "$1 (HTTP $code)"
  [ -s "$out" ] || die "$1 (HTTP 200, empty body)"
  [ -r "$out" ] || die "$1 (could not read response body)"
  LC_ALL=C grep -aq '[^[:space:]]' "$out" || die "$1 (HTTP 200, blank body)"
}

# read_md MODE WHAT [FILE...]: role_parts.py MODE. Exit 3 is a part that the reader cannot say the brief text of.
read_md() {
  local mode=$1 what=$2 rc=0
  shift 2
  uv run --quiet --script "$reader" "$mode" "$@" || rc=$?
  case $rc in
    0) ;;
    3) die "$what does not read as this script needs" ;;
    *) die "uv could not run $reader with markdown-it-py 4.4.0 (exit $rc)" ;;
  esac
}

# The x keeps the text's final newlines in $(...), and && keeps a failed read from printing it.
case ${1:-} in
  --cut)
    [ $# = 2 ] || die "usage: brief-parts.sh --cut FILE"
    text=$(read_md cut "the role file" <"$2" && printf x)
    printf '%s' "${text%x}"
    exit 0
    ;;
  --approve)
    [ $# = 2 ] || die "usage: brief-parts.sh --approve FILE"
    text=$(read_md approve "the part" <"$2" && printf x)
    printf '%s' "${text%x}"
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

scratch=$(mktemp -d) || die "could not make a temporary directory"
trap 'rm -rf -- "$scratch"' EXIT

# part MODE WHAT: the reader's text for $scratch/part, as the next part of the brief.
part() {
  local file=$scratch/${#parts[@]}.md
  read_md "$1" "$2" <"$scratch/part" >"$file"
  parts+=("$file")
}

parts=()
if fetch_part "$raw/core/common.md" layout-probe; then
  part approve core/common.md
  if [ -n "$role" ]; then
    fetch_part "$raw/core/$role.md"
    part approve "core/$role.md"
  fi
else
  [ "$?" -eq 44 ] || exit 1
  fetch_part "$raw/common.md"
  part approve common.md
  if [ -n "$role" ]; then
    fetch_part "$raw/$role.md"
    part cut "$role.md"
  fi
  fetch_part "$raw/pod.md"
  part pod pod.md
fi
[[ -f $mechanics && -r $mechanics ]] || die "$mechanics is missing or unreadable"
parts+=("$scratch/mechanics.md")
read_md approve "the skill's assets/interactive.md" <"$mechanics" >"$scratch/mechanics.md"
LC_ALL=C grep -aq '[^[:space:]]' "$scratch/mechanics.md" || die "$mechanics has no text for approve"
brief=$(read_md join "the brief" "${parts[@]}")
echo "brief parts from $repo at $sha" >&2
printf '%s\n' "$brief"
