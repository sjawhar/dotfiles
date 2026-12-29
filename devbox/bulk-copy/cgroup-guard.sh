#!/usr/bin/env bash
set -u
GUARD_INTERVAL=${GUARD_INTERVAL:-30}
GUARD_SLAB_HIGH=${GUARD_SLAB_HIGH:-$((1024 ** 3))}
GUARD_DRAIN_TO=${GUARD_DRAIN_TO:-$((256 * 1024 ** 2))}
GUARD_WRITE_TIMEOUT=${GUARD_WRITE_TIMEOUT:-120}
GUARD_ROOT=${GUARD_ROOT:-/sys/fs/cgroup}

cg() {
  if [[ -n ${GUARD_CG:-} ]]; then echo "$GUARD_CG"; return; fi
  local line
  line=$(grep -m1 '^0::' /proc/self/cgroup) || return 1
  echo "$GUARD_ROOT${line#0::}"
}
stat_of() { awk -v k="$2" '$1 == k {print $2; exit}' "$1/memory.stat"; }

reclaim() {
  local dir=$1 cur
  cur=$(cat "$dir/memory.current") || return 1
  if [[ -w $dir/memory.reclaim ]]; then
    echo "$cur" | timeout "$GUARD_WRITE_TIMEOUT" tee "$dir/memory.reclaim" >/dev/null 2>&1
  else
    echo "$cur" | timeout "$GUARD_WRITE_TIMEOUT" sudo -n tee "$dir/memory.reclaim" >/dev/null 2>&1
  fi
}

check() {
  local dir slab
  dir=$(cg) || return 0
  slab=$(stat_of "$dir" slab_reclaimable) || return 0
  [[ -n $slab ]] && (( slab > GUARD_SLAB_HIGH )) || return 0
  reclaim "$dir"
  echo "cgroup-guard: $dir slab_reclaimable $slab > $GUARD_SLAB_HIGH; after reclaim $(stat_of "$dir" slab_reclaimable)" >&2
}

drain() {
  local dir _
  dir=$(cg) || { echo "cgroup-guard: no cgroup v2 entry; nothing drained" >&2; return 0; }
  for _ in $(seq 1 20); do
    (( $(cat "$dir/memory.current") < GUARD_DRAIN_TO )) && break
    reclaim "$dir"
  done
  echo "cgroup-guard: drained $dir: memory.current=$(cat "$dir/memory.current") file=$(stat_of "$dir" file) slab_reclaimable=$(stat_of "$dir" slab_reclaimable)" >&2
}

run() {
  [[ ${1:-} == -- ]] && shift
  (( $# )) || { echo "usage: $0 run -- CMD [ARG...]" >&2; exit 2; }
  "$@" <&0 &
  local child=$! nap rc stopping=""
  trap 'stopping=1; kill -TERM "$child" 2>/dev/null' INT TERM
  while [[ -z $stopping ]] && kill -0 "$child" 2>/dev/null; do
    check
    sleep "$GUARD_INTERVAL" &
    nap=$!
    wait -n "$child" "$nap" 2>/dev/null
    kill "$nap" 2>/dev/null
  done
  wait "$child"; rc=$?
  trap - INT TERM
  drain
  exit "$rc"
}

case ${1:-} in
run) shift; run "$@" ;;
drain) drain ;;
check) check ;;
*) echo "usage: $0 run -- CMD [ARG...] | drain | check" >&2; exit 2 ;;
esac
