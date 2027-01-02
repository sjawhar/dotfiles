"""Exercise the module policy installer without changing the host's /etc."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from scripts.tests.test_arm_user_timer import write_stub

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers/devbox-no-nfs.sh"
SOURCE = DOTFILES / "devbox/modprobe.d/devbox-no-nfs.conf"


def test_installs_the_config_and_leaves_a_matching_copy_alone(tmp_path: Path) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    install_root = tmp_path / "root"
    config = install_root / "etc/modprobe.d/devbox-no-nfs.conf"
    write_stub(stubs, "sudo", '''
[[ "$1" == -n && "$2" == install && "${@: -1}" == "$INSTALL_ROOT/"* ]] || exit 2
shift
exec "$@"
''')
    env = {
        "PATH": f"{stubs}:/usr/bin:/bin",
        "INSTALL_ROOT": str(install_root),
        "INSTALL_OWNER": f"{os.getuid()}:{os.getgid()}",
    }

    def install() -> None:
        result = subprocess.run(["bash", str(INSTALLER)], env=env, capture_output=True,
                                text=True, check=False, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr

    install()
    expected = SOURCE.read_bytes()
    assert config.read_bytes() == expected
    first = config.stat()
    assert stat.S_IMODE(first.st_mode) == 0o644
    assert (first.st_uid, first.st_gid) == (os.getuid(), os.getgid())

    install()
    second = config.stat()
    assert (second.st_ino, second.st_mtime_ns) == (first.st_ino, first.st_mtime_ns)
    assert config.read_bytes() == expected

    config.chmod(0o666)
    install()
    assert stat.S_IMODE(config.stat().st_mode) == 0o644
    assert config.read_bytes() == expected
