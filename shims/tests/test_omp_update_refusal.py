"""shims/omp refuses `omp update`, which would put an upstream omp in place of the launcher.

`which omp` names this shim, a plain file, so omp's updater takes its binary path and writes over it. The dotfiles
take omp from mise.toml's pin instead. `omp update --check` installs nothing and still runs. The test runs the real
shim with a stand-in mise and a stand-in agent-session that records what reached it; omp takes a subcommand behind
leading flags too (`omp --model opus update`).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SHIM = Path(__file__).resolve().parents[1] / "omp"
REFUSAL = "'omp update' would put another omp in place of this launcher"


def run_shim(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    dotfiles = tmp_path / "dotfiles"
    for name, text in (("bin/mise", "#!/bin/bash\nexit 0\n"),
                       ("scripts/agent-session", '#!/bin/bash\nprintf "%s\\n" "$@" > "$LOG"\n')):
        path = dotfiles / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    (dotfiles / "mise.toml").touch()
    # shims/omp sources the checkout's overlay reader before it passes a call on to agent-session.
    reader = dotfiles / "scripts" / "overlay-env.sh"
    if not reader.is_symlink():
        reader.symlink_to(SHIM.parents[1] / "scripts" / "overlay-env.sh")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    log = tmp_path / "launched"
    log.unlink(missing_ok=True)
    proc = subprocess.run(["/bin/bash", str(SHIM), *args], cwd=tmp_path,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(home), "DOTFILES_DIR": str(dotfiles),
                               "TMPDIR": str(tmp_path), "OMP_MEMORY_MAX": "off", "LOG": str(log)},
                          capture_output=True, text=True, timeout=30, check=False)
    return proc, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.mark.parametrize("args", [
    ("update",),
    ("update", "--force"),
    ("--model", "opus", "update"),
    ("-p", "update"),
    ("-c", "update"),
    ("--cwd=/tmp", "update", "--channel", "stable"),
])
def test_an_update_is_refused_before_anything_runs(tmp_path: Path, args: tuple[str, ...]) -> None:
    proc, launched = run_shim(tmp_path, *args)
    assert proc.returncode == 2, proc.stderr
    assert REFUSAL in proc.stderr
    assert len(proc.stderr.strip().splitlines()) == 1, proc.stderr
    assert launched == []


@pytest.mark.parametrize("args", [
    ("update", "--check"),
    ("update", "-c"),
    ("--model", "opus", "update", "--check"),
    ("fix", "update"),
    ("fix the update script",),
    ("--", "update"),
    ("plugin", "update"),
])
def test_a_check_or_a_prompt_reaches_omp(tmp_path: Path, args: tuple[str, ...]) -> None:
    proc, launched = run_shim(tmp_path, *args)
    assert proc.returncode == 0, proc.stderr
    assert REFUSAL not in proc.stderr
    assert launched == ["omp", *args]
