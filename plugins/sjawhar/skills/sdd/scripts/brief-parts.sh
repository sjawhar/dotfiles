#!/usr/bin/env bash
# brief-parts.sh PURPOSE prints the role prompt parts of one sdd worker brief, joined with blank
# lines, for PURPOSE implement, acceptance, review or research. It reads Legion's main once
# (`git ls-remote`) and takes every part from that one commit, so a merge on main between two
# fetches cannot mix two layouts in one brief.
#
# Legion keeps its role prompts in packages/daemon/internal/prompts/roles/ in one of two layouts:
# - core/: core/common.md and core/<role>.md hold no daemon mechanics.
# - whole role files: common.md and the text of <role>.md above "## Working with Legion".
# The script appends Legion's interactive mechanics in both layouts: prompts/interactive.md, or
# roles/mechanics/interactive.md in commits from before that file moved out of roles/.
# The split layout's common file is probed directly. Only HTTP 404 selects the older layout.
# In either layout every part passes the marker filter Legion
# applies to every part for a project at `review_on_github: approve`: a line marked `approve` is
# kept without its marker, a line marked `comment` is left out.
#
# brief-parts.sh PURPOSE COMMIT reads the full commit COMMIT of Legion in place of main's, to check
# the script against a layout. brief-parts.sh --cut FILE prints the text that the script keeps of
# the whole role file FILE, and brief-parts.sh --approve FILE what it keeps of any other part, such
# as common.md.
#
# Each failure stops with `role prompt unavailable: <why>` and exit 1, and prints no part: a
# failed fetch, an empty or blank body, mechanics with no text for approve, a role file without exactly
# one "## Working with Legion" heading and text above it, a review_on_github marker that names
# neither approve nor comment, or a brief that still holds `<!--`.
set -euo pipefail

repo=cybermonklabs/legion
roles=packages/daemon/internal/prompts/roles

die() {
  echo "role prompt unavailable: $*" >&2
  exit 1
}

# A layout probe may return 44 on HTTP 404. Every other failed read stops.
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

# cut_role prints the whole role file on stdin above its one "## Working with Legion".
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

# for_approve prints the text on stdin with each line that ends in
# " <!-- review_on_github: approve -->" kept without that marker and each that ends in
# " <!-- review_on_github: comment -->" left out, as Legion's prompts.forReview composes every part
# for a project at approve. A marker that names neither, or any other `<!--`, stops.
for_approve() {
  awk '
    index($0, "<!-- review_on_github:") {
      line = $0
      if (sub(/ <!-- review_on_github: approve -->$/, "", line)) { out = out line "\n"; next }
      if ($0 ~ / <!-- review_on_github: comment -->$/) next
      print "a review_on_github marker names neither approve nor comment: " $0 > "/dev/stderr"
      bad = 1
      next
    }
    { out = out $0 "\n" }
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

# part ARG... appends the output of ARG... to parts; its failure stops the script.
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
# join prints parts separated by blank lines, ending with one newline.
join() {
  local first=1 text
  for text in "${parts[@]}"; do
    [ $first = 1 ] || printf '\n\n'
    printf '%s' "$text"
    first=0
  done
  printf '\n'
}

# Finish every read and filter before printing any part of the brief.
brief=$(join | for_approve)
mechanics_url=https://raw.githubusercontent.com/$repo/$sha/${roles%/roles}/interactive.md
if mechanics=$(fetch_part "$mechanics_url" layout-probe); then
  :
else
  [ "$?" -eq 44 ] || exit 1
  mechanics_url=$raw/mechanics/interactive.md
  mechanics=$(fetch_part "$mechanics_url")
fi
mechanics=$(for_approve <<<"$mechanics")
[[ $mechanics =~ [^[:space:]] ]] || die "$mechanics_url has no text for approve"
echo "brief parts from $repo at $sha" >&2
printf '%s\n\n%s\n' "$brief" "$mechanics"
