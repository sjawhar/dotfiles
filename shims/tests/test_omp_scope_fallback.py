"""Run the shim's launch branch with a scope runner that can fail before exec."""

import subprocess
from pathlib import Path

import pytest

SHIM = Path(__file__).resolve().parents[1] / "omp"


@pytest.mark.parametrize(("failure", "status", "launch"), [
    ("scope", 0, "unscoped"),
    ("session", 1, "scoped"),
    ("reaped", 1, "scoped"),
    ("none", 0, "scoped"),
])
def test_scope_fallback_launches_at_most_once(tmp_path: Path, failure: str, status: int, launch: str) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    agent = scripts / "agent-session"
    _ = agent.write_text('''#!/bin/bash
printf '%s:%s:%s\n' "${SCOPED:-unscoped}" "$1" "$2" >> "$LOG"
if [[ $FAILURE == reaped ]]; then
    rm -f -- "$TMPDIR"/omp-scope-start.*
fi
[[ $FAILURE != session && $FAILURE != reaped ]]
''')
    agent.chmod(0o755)
    text = SHIM.read_text()
    start = text.index("    if scope_probe ||")
    branch = text[start:].replace('\nfi\n\nexec ', '\n\nexec ', 1)
    prelude = '''set -euo pipefail
mem_max=4G tasks_max=1024
scope_probe() { systemd-run -- true; }
child_scope() { :; }
systemd-run() {
    while [[ $1 != -- ]]; do shift; done
    shift
    if [[ $1 == true ]]; then return 0; fi
    if [[ $FAILURE == scope ]]; then
        echo 'Failed to start transient scope unit: Connection timed out' >&2
        return 1
    fi
    SCOPED=scoped "$@"
}
'''
    log = tmp_path / "launches"
    proc = subprocess.run(["/bin/bash", "-c", prelude + branch, "omp", "literal $arg"], cwd=tmp_path,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "DOTFILES_DIR": str(tmp_path),
                               "TMPDIR": str(tmp_path), "LOG": str(log), "FAILURE": failure},
                          capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == status, proc.stderr
    assert log.read_text().splitlines() == [f"{launch}:omp:literal $arg"]
    assert ("starting without a memory ceiling" in proc.stderr) == (failure == "scope")
