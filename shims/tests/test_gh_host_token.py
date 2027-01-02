#!/usr/bin/env python3
"""gh outside an agent session on a machine with no person's GitHub login gets the App's token.

On a dev box a host shell's gh had no token. Where the machine's own git config names
`gh-app.host-profile` (installers/gh-app-host.sh), shims/gh mints an installation token for the
call's target owner with `gh-app-token <profile> --owner OWNER` and gives it to gh as GH_TOKEN. A
call that names no owner takes GH_DEFAULT_OWNER, from the caller or the private overlay's env.sh.
gh-app-token and the real gh are stubs that record how they were called.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SHIMS = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from stdin_cases import SSH_CONNECTION, SSH_TTY, run_with_tty, run_without_tty  # noqa: E402
PROFILE = "[gh-app]\n\thost-profile = agent\n"
DEFAULT_OWNER = "example-org"


def executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


class HostToken(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-host-token-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.calls = self.tmp / "calls"
        stubs, real = self.tmp / "stubs", self.tmp / "real"
        stubs.mkdir()
        real.mkdir()
        executable(stubs / "gh-app-token",
                   f'echo "gh-app-token $* life=$GH_APP_TOKEN_MIN_LIFETIME" >> "{self.calls}"\n'
                   'if [[ "$3" == upstream ]]; then echo ghp_PERSONAL; else echo "ghs_APP_$3"; fi')
        executable(real / "gh", f'echo "real gh $* token=${{GH_TOKEN:-none}}" >> "{self.calls}"')
        self.env = {
            "HOME": str(self.home), "LANG": "C.UTF-8", "TMPDIR": str(self.tmp),
            "PATH": os.pathsep.join([str(stubs), str(SHIMS), str(real), "/usr/bin", "/bin"]),
            "KNIVES_GH_BYPASS": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "DOTFILES_DIR": str(self.tmp / "dotfiles"),
        }
        self.overlay_env = self.tmp / "dotfiles" / ".secrets" / "dotfiles" / "env.sh"
        self.overlay_env.parent.mkdir(parents=True)
        self.overlay_env.write_text(f"GH_DEFAULT_OWNER={DEFAULT_OWNER}\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def machine_config(self, text: str = PROFILE) -> None:
        path = self.home / ".config" / "git" / "config"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def gh(self, *argv: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["gh", *argv], env={**self.env, **env}, capture_output=True, text=True,
                              cwd=cwd or self.tmp, timeout=60, check=False)

    def recorded(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_api_repos_path_names_the_owner(self):
        self.machine_config()
        self.gh("api", "repos/acme/tools", "--jq", ".full_name")
        self.assertEqual(self.recorded(), [
            "gh-app-token agent --owner acme life=1800",
            "real gh api repos/acme/tools --jq .full_name token=ghs_APP_acme",
        ])

    def test_repo_flags_name_the_owner(self):
        self.machine_config()
        for argv in (["pr", "list", "-R", "sjawhar/dotfiles"], ["pr", "list", "--repo=sjawhar/dotfiles"],
                     ["pr", "list", "-Rsjawhar/dotfiles"], ["pr", "list", "--repo", "github.com/sjawhar/dotfiles"]):
            self.calls.unlink(missing_ok=True)
            self.gh(*argv)
            self.assertEqual(self.recorded()[0], "gh-app-token agent --owner sjawhar life=1800", argv)

    def test_gh_repo_env_names_the_owner(self):
        self.machine_config()
        self.gh("issue", "list", GH_REPO="sjawhar/legion")
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner sjawhar life=1800")

    def test_origin_remote_names_the_owner(self):
        self.machine_config()
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], env=self.env, check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/METR/vivaria.git"],
                       env=self.env, check=True)
        self.gh("pr", "list", cwd=repo)
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner METR life=1800")

    def test_no_target_takes_the_overlays_default_owner(self):
        self.machine_config()
        result = self.gh("api", "user")
        self.assertEqual(self.recorded(), [f"gh-app-token agent --owner {DEFAULT_OWNER} life=1800",
                                           f"real gh api user token=ghs_APP_{DEFAULT_OWNER}"])
        self.assertNotIn("private overlay", result.stderr)

    def test_a_default_owner_the_caller_exports_wins_over_the_overlay(self):
        self.machine_config()
        self.gh("api", "user", GH_DEFAULT_OWNER="caller-org")
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner caller-org life=1800")

    def test_without_the_overlay_a_call_with_no_owner_mints_nothing_and_says_so(self):
        """No owner and no default owner: no token is minted for a guessed owner, gh still runs
        (with no token), and one line says GH_DEFAULT_OWNER comes from the overlay."""
        self.machine_config()
        self.overlay_env.unlink()
        result = self.gh("api", "user")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.recorded(), ["real gh api user token=none"])
        self.assertIn("names no owner", result.stderr)
        self.assertIn("no default owner is set", result.stderr)
        self.assertIn(f"GH_DEFAULT_OWNER, the owner such a call takes, comes from the private overlay at "
                      f"{self.overlay_env.parent}", result.stderr)
        with self.subTest("a call that names its owner needs no overlay"):
            self.calls.unlink()
            result = self.gh("api", "repos/acme/x")
            self.assertEqual(self.recorded()[0], "gh-app-token agent --owner acme life=1800")
            self.assertNotIn("private overlay", result.stderr)

    def test_a_personal_fallback_token_is_not_used(self):
        self.machine_config()
        result = self.gh("api", "repos/upstream/x")
        self.assertIn("no GitHub App installation token for owner upstream", result.stderr)
        self.assertEqual(self.recorded()[1], "real gh api repos/upstream/x token=none")

    def test_a_caller_token_wins(self):
        self.machine_config()
        for var in ("GH_TOKEN", "GITHUB_TOKEN"):
            self.calls.unlink(missing_ok=True)
            self.gh("api", "user", **{var: "ghs_CALLER"})
            self.assertFalse(any(c.startswith("gh-app-token") for c in self.recorded()), var)

    def test_without_a_host_profile_nothing_is_minted(self):
        self.gh("api", "user")
        self.assertEqual(self.recorded(), ["real gh api user token=none"])

    def test_auth_verbs_reach_the_real_gh_unchanged(self):
        self.machine_config()
        self.gh("auth", "status")
        self.assertEqual(self.recorded(), ["real gh auth status token=none"])

    def test_a_call_over_ssh_takes_the_agent_route_and_mints_no_host_token(self):
        """An agent's gh has only a placeholder login, so with KNIVES_GH_BYPASS (this class's knives-free route) the
        agent route refuses the call before gh runs: the refusal is that route's, and no host token is minted."""
        self.machine_config()
        result = run_without_tty(["gh", "api", "repos/acme/x"],
                                 env={**self.env, "SSH_CONNECTION": SSH_CONNECTION,
                                      "DOTFILES_DIR": str(SHIMS.parent)},
                                 cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("gh shim: REFUSED: `gh api …`", result.stderr)
        self.assertIn("KNIVES_GH_BYPASS is set", result.stderr)
        self.assertEqual(self.recorded(), [])

    def test_a_persons_ssh_session_still_gets_the_host_token(self):
        self.machine_config()
        result = run_without_tty(["gh", "api", "repos/acme/x"],
                                 env={**self.env, "SSH_CONNECTION": SSH_CONNECTION, "SSH_TTY": SSH_TTY},
                                 cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.recorded()[-1], "real gh api repos/acme/x token=ghs_APP_acme")

    def test_gh_auth_status_in_a_persons_pane_with_no_ssh_tty_is_the_persons(self):
        self.machine_config()
        result = run_with_tty(["gh", "auth", "status"], env={**self.env, "SSH_CONNECTION": SSH_CONNECTION},
                              cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("non-interactive SSH", result.stderr)
        self.assertEqual(self.recorded(), ["real gh auth status token=none"])

    def test_a_persons_pane_with_no_ssh_tty_gets_the_host_token(self):
        self.machine_config()
        result = run_with_tty(["gh", "api", "repos/acme/x"],
                              env={**self.env, "SSH_CONNECTION": SSH_CONNECTION}, cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("non-interactive SSH", result.stderr)
        self.assertEqual(self.recorded()[-1], "real gh api repos/acme/x token=ghs_APP_acme")


if __name__ == "__main__":
    unittest.main()
