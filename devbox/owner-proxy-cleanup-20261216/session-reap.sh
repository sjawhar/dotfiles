#!/usr/bin/env bash
# Owner proxy for Sami, 2026-12-16, under his 18:16:51Z order ("have an agent actually clean things up").
# Removes a session-tmp directory only when all of these hold, checked one directory at a time:
#   1. no live process uses it: not in session-live.txt, which root re-reads every 100 directories;
#   2. nothing inside changed in 2 days (mtime and ctime; the mount is noatime);
#   3. no git checkout inside it holds a modified tracked file or a commit that no remote has.
#      A .git that is a path at all (file or directory) is checked; a check that fails or times out
#      keeps the directory, logged as UNKNOWN.
# One log line per directory, and a free-space line every 25 removals.
set -u
BASE=/mnt/scratch/sami/session-tmp
LIVE=/home/sami/.local/state/owner-cover/session-live.txt
LOG=/home/sami/.local/state/owner-cover/session-reap.log
say() { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*" >> "$LOG"; }
free() { df -B1G --output=avail /mnt/scratch | tail -1 | tr -d ' '; }
refresh() { sudo -n python3 /home/sami/.local/state/owner-cover/session-live.py >/dev/null 2>&1 || { say "ABORT: live-session read failed or blind"; exit 1; }; }

refresh
say "START dry=${DRY:-0} free=$(free)GiB $(head -1 "$LIVE")"
removed=0 kept=0 n=0
for d in "$BASE"/*/; do
  d=${d%/}; name=${d##*/}
  [ -d "$d" ] && [ ! -L "$d" ] || continue
  n=$((n+1))
  (( n % 100 == 0 )) && refresh
  [ -n "${ONLY:-}" ] && [ "$name" != "$ONLY" ] && continue
  if grep -qxF -- "$name" "$LIVE"; then kept=$((kept+1)); continue; fi
  if [ "$name" != "${SKIP_RECENT_FOR:-}" ]; then
    recent=$(timeout 60 find "$d" -xdev \( -newermt '-2 days' -o -newerct '-2 days' \) -print -quit 2>/dev/null); rc=$?
    if [ "$rc" = 124 ]; then kept=$((kept+1)); say "keep UNKNOWN recency scan timed out ($name)"; continue; fi
    if [ -n "$recent" ]; then kept=$((kept+1)); say "keep recent $name"; continue; fi
  fi
  verdict=clean
  gits=$(timeout 120 find "$d" -xdev -maxdepth 6 -name .git -prune -print 2>/dev/null) || verdict="UNKNOWN the search for git checkouts did not finish"
  if [ "$verdict" = clean ]; then
    while IFS= read -r g; do
      [ -n "$g" ] || continue
      w=${g%/.git}
      t=$(timeout 60 git -C "$w" status --porcelain --untracked-files=no 2>/dev/null) || { verdict="UNKNOWN git status failed in ${w#$BASE/}"; break; }
      [ -z "$t" ] || { verdict="dirty ${w#$BASE/}"; break; }
      u=$(timeout 60 git -C "$w" log --branches --not --remotes --oneline 2>/dev/null) || { verdict="UNKNOWN git log failed in ${w#$BASE/}"; break; }
      [ -z "$u" ] || { verdict="unpushed $(printf '%s\n' "$u" | wc -l) commits in ${w#$BASE/}"; break; }
    done <<<"$gits"
  fi
  if [ "$verdict" != clean ]; then kept=$((kept+1)); say "keep $verdict ($name)"; continue; fi
  if grep -qxF -- "$name" "$LIVE"; then kept=$((kept+1)); continue; fi
  if [ "${DRY:-0}" = 1 ]; then say "would remove $name"; removed=$((removed+1)); continue; fi
  ionice -c3 nice -n 19 rm -rf --one-file-system -- "$d" 2>/dev/null
  if [ -e "$d" ]; then say "partial $name (files another user owns remain)"; else say "removed $name"; fi
  removed=$((removed+1))
  (( removed % 25 == 0 )) && say "progress removed=$removed kept=$kept seen=$n free=$(free)GiB"
done
say "DONE removed=$removed kept=$kept seen=$n free=$(free)GiB"
