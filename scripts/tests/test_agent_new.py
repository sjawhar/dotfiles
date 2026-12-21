"""Exercise agent-new's launch command without creating a pod or a box."""

import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest


SCRIPT = Path(os.environ.get("AGENT_NEW_UNDER_TEST", Path(__file__).resolve().parents[1] / "agent-new"))


@pytest.fixture
def launcher(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".dotfiles").symlink_to(tmp_path, target_is_directory=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.jsonl"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "DOTFILES_DIR": str(tmp_path),
        "TEST_CALL_LOG": str(log),
        "TEST_HOST": "sami-devbox",
        "TEST_GOOGLE_VM": "0",
        "TEST_LAUNCH_EXIT": "0",
    }
    env.pop("TMUX_PANE", None)
    env.pop("AGENTBOX_HOST", None)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    on_google_vm = scripts / "on-google-vm"
    on_google_vm.write_text('#!/bin/sh\nexit "$TEST_GOOGLE_VM"\n')
    on_google_vm.chmod(0o755)
    command = bin_dir / "command"
    command.write_text(
        "#!/usr/bin/python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "tool = Path(sys.argv[0]).name\n"
        "args = sys.argv[1:]\n"
        "if tool == 'hostname':\n"
        "    print(os.environ['TEST_HOST'])\n"
        "else:\n"
        "    with open(os.environ['TEST_CALL_LOG'], 'a') as out:\n"
        "        print(json.dumps([tool, *args]), file=out)\n"
        "    if tool == 'tmux' and args[0] == 'has-session':\n"
        "        sys.exit(1)\n"
        "    if tool == 'tmux':\n"
        "        print('%99')\n"
        "    sys.exit(int(os.environ['TEST_LAUNCH_EXIT']))\n"
    )
    command.chmod(0o755)
    for name in ("hostname", "tmux", "agentbox", "omp", "agent-workspace"):
        (bin_dir / name).symlink_to(command.name)
    helper = tmp_path / ".secrets" / "devpods" / "launch-agent"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "#!/usr/bin/python3\n"
        "import json, os, sys\n"
        "with open(os.environ['TEST_CALL_LOG'], 'a') as out:\n"
        "    print(json.dumps(['launch-agent', sys.argv[1:], sys.stdin.read()]), file=out)\n"
        "sys.exit(int(os.environ['TEST_LAUNCH_EXIT']))\n"
    )
    helper.chmod(0o755)

    def call(*args, missing_helper=False, **overrides):
        log.unlink(missing_ok=True)
        if missing_helper:
            helper.unlink()
        out = subprocess.run(
            ["bash", str(SCRIPT), *args], cwd=tmp_path, env={**env, **overrides},
            text=True, capture_output=True, timeout=10,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return out, calls

    return call


def launch_arguments(calls):
    assert len(calls) == 1, calls
    tool, args, brief = calls[0]
    assert tool == "launch-agent", calls
    return args, brief


def test_issue_fanout_uses_engineering_pod_without_local_worktree(launcher):
    out, calls = launcher("--session", "ci-fanout", "--name", "infra-9369", "INFRA-9369")
    assert out.returncode == 0, out.stderr
    args, brief = launch_arguments(calls)
    assert args == ["infra-9369", "infra-9369", "large"]
    assert brief == (
        "Your task is dispatch://INFRA-9369. Read it with `dispatch read --issue INFRA-9369`, "
        "claim it, and finish it to the goal and acceptance its spec states."
    )


def test_coordinator_inside_a_devbox_box_uses_engineering_pod(launcher):
    out, calls = launcher("INFRA-9369", TEST_HOST="container-hostname", AGENTBOX_HOST="sami-devbox")
    assert out.returncode == 0, out.stderr
    args, _ = launch_arguments(calls)
    assert args == ["infra-9369", "infra-9369", "large"]


def test_box_uses_mounted_host_launcher_not_image_dotfiles(launcher, tmp_path):
    out, calls = launcher(
        "INFRA-9369", TEST_HOST="container-hostname", AGENTBOX_HOST="sami-devbox",
        DOTFILES_DIR=str(tmp_path / "image-dotfiles"),
    )
    assert out.returncode == 0, out.stderr
    args, _ = launch_arguments(calls)
    assert args == ["infra-9369", "infra-9369", "large"]


def test_docker_opt_in_reaches_private_launcher(launcher):
    out, calls = launcher("--docker", "INFRA-9369")
    assert out.returncode == 0, out.stderr
    args, _ = launch_arguments(calls)
    assert args == ["--docker", "infra-9369", "infra-9369", "large"]


def test_file_brief_preserves_punctuation_and_trailing_lines(launcher, tmp_path):
    brief = tmp_path / "two words.md"
    text = "- Literal `touch should-not-exist` and $(HOME), $$, with 'quotes' and \\slashes.\n\n"
    brief.write_text(text)
    title = "CI: John's `$build`, stage 2"
    out, calls = launcher("--title", title, "--role", "exact-role", "--size", "small", f"@{brief}")
    assert out.returncode == 0, out.stderr
    assert launch_arguments(calls) == (["exact-role", title, "small"], text)
    assert not (tmp_path / "should-not-exist").exists()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "origin.git"
    checkout = tmp_path / "home" / "src" / "agent-infra"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", remote], check=True)
    git = ["git", "-C", str(checkout)]
    subprocess.run([*git, "init", "-q", "--initial-branch=main"], check=True)
    url = "git@github.com:theorem-labs/agent-infra.git"
    subprocess.run([*git, "remote", "add", "origin", url], check=True)
    subprocess.run([*git, "config", f"url.{remote}.insteadOf", url], check=True)
    subprocess.run(
        [*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "--allow-empty", "-qm", "base"], check=True,
    )
    subprocess.run([*git, "push", "-q", "origin", "main"], check=True)
    return git, checkout


@pytest.mark.parametrize("case", ["default", "origin-branch", "local-only", "explicit-base"])
def test_existing_coordinator_repo_argument_clones_the_requested_ref(launcher, repo, case):
    git, checkout = repo
    cmd = ["--session", "ci-fanout", "--repo", "agent-infra", "--name", "infra-9369"]
    if case != "default":
        subprocess.run([*git, "branch", "infra-9369"], check=True)
    if case == "origin-branch":
        subprocess.run([*git, "push", "-q", "origin", "infra-9369"], check=True)
        subprocess.run([*git, "update-ref", "-d", "refs/remotes/origin/infra-9369"], check=True)
    if case == "explicit-base":
        subprocess.run([*git, "push", "-q", "origin", "infra-9369"], check=True)
        cmd += ["--base", "origin/main"]
    out, calls = launcher(*cmd, "INFRA-9369")
    if case == "local-only":
        assert out.returncode == 2, out.stderr
        assert "infra-9369" in out.stderr
        assert "local" in out.stderr
        assert calls == []
        return
    assert out.returncode == 0, out.stderr
    args, _ = launch_arguments(calls)
    ref = "infra-9369" if case == "origin-branch" else "main"
    assert args == ["infra-9369", "infra-9369", "large", f"theorem-labs/agent-infra@{ref}"]
    assert not (checkout.parent / "agent-infra-infra-9369").exists()


def test_explicit_heads_ref_keeps_branch_named_under_origin(launcher, repo):
    git, _ = repo
    subprocess.run([*git, "push", "-q", "origin", "HEAD:refs/heads/origin/topic",
                    "HEAD:refs/heads/topic"], check=True)
    out, calls = launcher("--repo", "agent-infra", "--base", "refs/heads/origin/topic", "INFRA-9369")
    assert out.returncode == 0, out.stderr
    args, _ = launch_arguments(calls)
    assert args[-1] == "theorem-labs/agent-infra@origin/topic"


def test_missing_private_launcher_does_not_start_anything(launcher):
    out, calls = launcher("INFRA-9369", missing_helper=True)
    assert out.returncode != 0
    assert ".secrets/devpods/launch-agent" in out.stderr
    assert calls == []


def test_pod_launch_failure_does_not_fall_back(launcher):
    out, calls = launcher("INFRA-9369", TEST_LAUNCH_EXIT="23")
    assert out.returncode == 23
    launch_arguments(calls)


@pytest.mark.parametrize("mode", ["--box", "--host"])
def test_devbox_explicit_local_modes_are_refused(launcher, mode):
    out, calls = launcher(mode, "INFRA-9369")
    assert out.returncode != 0
    assert "sami-devbox" in out.stderr
    assert calls == []


@pytest.mark.parametrize(("google_vm", "wanted"), [("0", "agentbox new"), ("1", "omp ")])
def test_unrelated_hosts_keep_tmux_routing(launcher, google_vm, wanted):
    out, calls = launcher("INFRA-9369", TEST_HOST="unrelated-host", TEST_GOOGLE_VM=google_vm)
    assert out.returncode == 0, out.stderr
    assert [argv[1] for argv in calls] == ["has-session", "new-session"]
    shell_command = calls[-1][-1]
    assert shell_command.startswith(f"export OMP_CONTEXT=theorem; {wanted}")
    assert "dispatch read --issue INFRA-9369" in " ".join(shlex.split(shell_command)).replace("\\`", "`")


@pytest.mark.parametrize(("host", "command", "refused"), [
    ("sami-devbox", ["omp", "Start a new lane"], True),
    pytest.param("sami-devbox", ["/opt/omp/bin/omp", "Fresh"], True, id="absolute-omp"),
    ("sami-devbox", ["omp", "--", "--resume", "literal brief"], True),
    ("sami-devbox", ["omp", "--system-prompt", "--resume", "New brief"], True),
    ("sami-devbox", ["omp", "--system-prompt", "--resume=existing-session"], True),
    ("sami-devbox", ["omp", "--system-prompt", "--", "--restore", "existing-session"], False),
    ("sami-devbox", ["omp", "--resume", "existing-session"], False),
    ("sami-devbox", ["omp", "--resume"], False),
    ("sami-devbox", ["omp", "--restore", "existing-session"], False),
    ("sami-devbox", ["omp", "--restore=existing-session"], False),
    ("sami-devbox", ["omp", "--resume", "existing-session", "--fork=other-session"], True),
    pytest.param("sami-devbox", ["omp", "-c", "00000000-0000-4000-8000-000000000001"], False, id="continue-id"),
    pytest.param("sami-devbox", ["omp", "-c", "--no-extensions", "00000000-0000-4000-8000-000000000001"],
                 False, id="continue-id-after-option"),
    pytest.param("sami-devbox", ["omp", "--system-prompt", "-c", "-c",
                                "00000000-0000-4000-8000-000000000001", "Start a new lane"],
                 True, id="continue-flag-in-option-value"),
    pytest.param("sami-devbox", ["omp", "--no-extensions", "--plan", "--profile=default", "-c",
                                "00000000-0000-4000-8000-000000000001"],
                 True, id="profile-strip-consumes-continue"),
    pytest.param("sami-devbox", ["omp", "--no-extensions", "--plan", "--profile", "default", "--resume",
                                "00000000-0000-4000-8000-000000000001"],
                 True, id="profile-strip-consumes-resume"),
    pytest.param("sami-devbox", ["omp", "--no-extensions", "--plan=opus", "--profile=default", "-c",
                                "00000000-0000-4000-8000-000000000001"],
                 False, id="inline-plan-does-not-consume-continue"),
    pytest.param("sami-devbox", ["omp", "--continue"], True, id="bare-continue"),
    ("sami-devbox", ["omp", "--resume=--hidden", "literal brief"], False),
    ("sami-devbox", ["omp", "-p", "--no-session", "Test transient sandbox"], False),
    ("sami-devbox", ["omp", "--print=true", "--no-session=true", "Transient"], False),
    pytest.param("sami-devbox", ["omp", "--mode=json", "--no-session", "Transient"], False, id="json-once"),
    ("sami-devbox", ["omp", "--print", "--no-session", "--mode=rpc"], True),
    pytest.param("sami-devbox", ["omp", "acp", "--print", "--no-session"], True, id="acp-server"),
    pytest.param("sami-devbox", ["omp", "-p", "--no-session", "acp"], True, id="acp-after-flags"),
    pytest.param("sami-devbox", ["omp", "-p", "--no-session", "--", "acp"], False, id="acp-as-text"),
    pytest.param("sami-devbox", ["omp", "-p", "--no-session", "join", "example.test/link"], True, id="join-interactive"),
    ("sami-devbox", ["omp", "--system-prompt", "--no-session", "--print", "Persistent"], True),
    ("sami-devbox", ["omp", "-p", "--", "--no-session is brief text"], True),
    ("sami-devbox", ["bash", "-c", "echo omp"], False),
    ("another-google-vm", ["omp", "Start a new lane"], False),
])
def test_agentbox_new_refuses_only_fresh_omp_on_sami_devbox(tmp_path, host, command, refused):
    agentbox = Path(os.environ.get("AGENTBOX_UNDER_TEST", SCRIPT.with_name("agentbox")))
    lane = tmp_path / "lane"
    lane.mkdir()
    mounts = tmp_path / "agentbox"
    mounts.mkdir()
    (mounts / "mounts").touch()
    broker = tmp_path / "agent-secrets"
    broker.mkdir()
    for name in ("broker-url.sh", "machine-route.sh"):
        (broker / name).touch()  # Neither helper is called before disk preflight.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    not_live = scripts / "omp-session-live"
    not_live.write_text("#!/bin/sh\nexit 1\n")
    not_live.chmod(0o755)
    preflight = """
id() { if [[ "$*" == -un ]]; then echo launcher-fixture; else command id "$@"; fi; }
source "$1"
shift
check_box_disk_space() { echo BOX-PREFLIGHT; exit 43; }
cmd_new "$@"
"""
    # Stop at the disk preflight before the real script can build an image or create a container.
    out = subprocess.run(
        ["bash", "-c", preflight, "box-preflight", str(agentbox), "--dir", str(lane), "--", *command],
        env={
            "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
            "DOTFILES_DIR": str(tmp_path), "AGENTBOX_BOXES": str(tmp_path / "boxes"), "AGENTBOX_DISK": "0",
            "AGENTBOX_HOST": host, "AGENTBOX_SCRATCH": str(tmp_path / "scratch"),
        },
        text=True, capture_output=True, timeout=10,
    )
    if refused:
        assert out.returncode == 2, (out.stdout, out.stderr)
        assert "agent-new" in out.stderr
        assert "BOX-PREFLIGHT" not in out.stdout
    else:
        assert out.returncode == 43, (out.stdout, out.stderr)
        assert out.stdout.strip() == "BOX-PREFLIGHT"
