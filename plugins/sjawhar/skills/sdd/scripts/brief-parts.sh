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
    { if (substr($0, length($0), 1) == "\r") $0 = substr($0, 1, length($0) - 1) }
    $0 == "## Working with Legion" { heads++; cut = 1; next }
    cut { next }
    { out = out $0 "\n"; if ($0 ~ /[^[:space:]]/) text = 1 }
    END {
      if (heads != 1) { print "the role file holds " heads + 0 " \"## Working with Legion\" headings, not 1" > "/dev/stderr"; exit 1 }
      if (!text) { print "the role file holds no text above \"## Working with Legion\"" > "/dev/stderr"; exit 1 }
      printf "%s", out
    }' || die "the role file does not cut as this script reads it"
}

pod_sections() {
  awk '
    function lead(line,   n) {
      for (n = 0; n < 3 && substr(line, n + 1, 1) == " "; n++) {}
      return n
    }
    function opens_block(line,   c) {
      line = substr(line, lead(line) + 1)
      c = substr(line, 2, 1)
      if (substr(line, 1, 3) == "```" || substr(line, 1, 3) == "~~~") return 1
      return substr(line, 1, 1) == "<" && c != "" && index("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz/!?", c)
    }
    function labeled(line,   c, n, rest) {
      line = substr(line, lead(line) + 1)
      c = substr(line, 1, 1)
      if (c == "-" || c == "*" || c == "+") n = 1
      else {
        for (n = 0; n < 9 && (c = substr(line, n + 1, 1)) != "" && index("0123456789", c); n++) {}
        c = substr(line, n + 1, 1)
        if (n == 0 || (c != "." && c != ")")) return 0
        n++
      }
      c = substr(line, n + 1, 1)
      if (c != " " && c != "\t") return 0
      for (; substr(line, n + 1, 1) == " " || substr(line, n + 1, 1) == "\t"; n++) {}
      rest = substr(line, n + 1)
      return index(rest, "**Comments and guides.**") == 1 || index(rest, "**GitHub App budget.**") == 1 || index(rest, "**CI reads.**") == 1
    }
    function heading(line,   c, n) {
      for (n = 0; substr(line, n + 1, 1) == "#"; n++) {}
      c = substr(line, n + 1, 1)
      return n >= 1 && n <= 6 && (c == "" || c == " " || c == "\t")
    }
    /^[ \t]*$/ { if (take) blank = blank $0 "\n"; next }
    take && /^ [^ \t]/ {
      print "a line in the \"" take "\" section is indented by one space: " $0 > "/dev/stderr"
      bad = 1
      next
    }
    take && /^[ \t]/ { out = out blank $0 "\n"; blank = ""; next }
    opens_block($0) {
      print "a line outside the three sections opens a code fence or an HTML block: " $0 > "/dev/stderr"
      bad = 1
      next
    }
    labeled($0) && !/^- \*\*(Comments and guides|GitHub App budget|CI reads)\.\*\* / {
      print "a line outside the three sections starts an item with a section label in another form: " $0 > "/dev/stderr"
      bad = 1
      next
    }
    /^[ \t]/ { next }
    take && blank == "" && !/^- / && !heading($0) {
      print "a line after the \"" take "\" section is not indented and starts no item or heading: " $0 > "/dev/stderr"
      bad = 1
    }
    { take = ""; blank = "" }
    /^- \*\*Comments and guides\.\*\* / { take = "Comments and guides"; seen[take]++ }
    /^- \*\*GitHub App budget\.\*\* / { take = "GitHub App budget"; seen[take]++ }
    /^- \*\*CI reads\.\*\* / { take = "CI reads"; seen[take]++ }
    take { out = out $0 "\n" }
    END {
      if (bad) exit 1
      if (seen["Comments and guides"] != 1 || seen["GitHub App budget"] != 1 || seen["CI reads"] != 1) {
        print "the pod role file holds " seen["Comments and guides"] + 0 " \"Comments and guides\", " seen["GitHub App budget"] + 0 " \"GitHub App budget\" and " seen["CI reads"] + 0 " \"CI reads\" sections, not 1 of each" > "/dev/stderr"
        exit 1
      }
      printf "## From the pod role prompt\n\n"
      printf "These sections are not Legion-only steps: follow them. Where the role text tells you to give a worker the shared **Comments and guides** rule, give it that section. The CI instructions name the **GitHub App budget** section, and the **CI reads** section says to give it and **CI reads** to each brief that can read GitHub: give both with the CI instructions in each brief you write that can read GitHub.\n\n"
      printf "%s", out
    }' || die "the pod role file does not read as this script reads it"
}

for_approve() {
  awk '
    function ends(suffix) {
      return length($0) >= length(suffix) && substr($0, length($0) - length(suffix) + 1) == suffix
    }
    function drops(name, kept, dropped,   marker) {
      if (!index($0, "<!-- " name ":")) return 0
      marker = " <!-- " name ": " kept " -->"
      if (ends(marker)) { $0 = substr($0, 1, length($0) - length(marker)); return 0 }
      if (!ends(" <!-- " name ": " dropped " -->")) {
        print "a " name " marker names neither " kept " nor " dropped " at the end of its line: " $0 > "/dev/stderr"
        bad = 1
      }
      return 1
    }
    {
      if (substr($0, length($0), 1) == "\r") $0 = substr($0, 1, length($0) - 1)
      first = index($0, "<!--")
    }
    first && index(substr($0, first + 4), "<!--") {
      print "a line holds more than one <!--: " $0 > "/dev/stderr"
      bad = 1
      next
    }
    drops("review_on_github", "approve", "comment") { next }
    drops("task_by_command", "yes", "no") { next }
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
  pod=$(fetch_part "$raw/pod.md")
  pod=$(for_approve <<<"$pod")
  part pod_sections <<<"$pod"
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
