"""Run the devbox installer step against a stub system manager, never the host."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.tests.test_arm_user_timer import write_stub

INSTALLER = Path(__file__).resolve().parents[2] / "installers/devbox-mask-networkd-dispatcher.sh"


@pytest.mark.parametrize(
    ("enabled", "active", "expected_write"),
    [
        ("enabled", "active", "mask\nstop\n"),
        ("disabled", "inactive", "mask\n"),
        ("masked-runtime", "inactive", "mask\n"),
        ("masked", "active", "stop\n"),
        ("masked", "inactive", ""),
    ],
)
def test_devbox_masks_and_stops_networkd_dispatcher(
    tmp_path: Path, enabled: str, active: str, expected_write: str,
) -> None:
    _ = (tmp_path / "enabled").write_text(enabled, encoding="utf-8")
    _ = (tmp_path / "active").write_text(active, encoding="utf-8")
    writes = tmp_path / "writes"
    writes.touch()
    write_stub(tmp_path, "sudo", '''
[[ "$1" == -n && "$2" == systemctl ]] || exit 2
shift 2
export STUB_PRIVILEGED=yes
exec "$STUB_DIR/systemctl" "$@"
''')
    write_stub(tmp_path, "systemctl", r'''
[[ "${@: -1}" == networkd-dispatcher.service ]] || exit 2
case "${*:1:$#-1}" in
    'show --property=UnitFileState --value') cat "$STUB_DIR/enabled" ;;
    'show --property=ActiveState --value') cat "$STUB_DIR/active" ;;
    mask|'mask --now'|stop)
        [[ "${STUB_PRIVILEGED:-}" == yes ]] || exit 2
        printf '%s\n' "${*:1:$#-1}" >>"$STUB_DIR/writes"
        # systemd 255 can return success from mask --now even when stop fails.
        if [[ "$1" == mask ]]; then printf masked >"$STUB_DIR/enabled"; fi
        if [[ "$1" == stop ]]; then printf inactive >"$STUB_DIR/active"; fi
        ;;
    *) exit 2 ;;
esac
''')
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "STUB_DIR": str(tmp_path)}

    for _ in range(2):
        result = subprocess.run(["bash", str(INSTALLER)], env=env, capture_output=True,
                                text=True, check=False, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "enabled").read_text(encoding="utf-8") == "masked"
        assert (tmp_path / "active").read_text(encoding="utf-8") == "inactive"
        assert writes.read_text(encoding="utf-8") == expected_write
