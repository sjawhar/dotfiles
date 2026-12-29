#!/bin/bash
set -euo pipefail

unit=networkd-dispatcher.service
state="$(systemctl show --property=UnitFileState --value "$unit")"
if [[ "$state" == bad ]]; then
    echo "Cannot read the unit-file state for $unit" >&2
    exit 1
fi
if [[ "$state" != masked ]]; then
    sudo -n systemctl mask "$unit"
fi

active="$(systemctl show --property=ActiveState --value "$unit")"
case "$active" in
    inactive|failed) ;;
    '') echo "Cannot read the active state for $unit" >&2; exit 1 ;;
    *) sudo -n systemctl stop "$unit" ;;
esac
