#!/usr/bin/env python3
"""Exercise Git and Jujutsu pushes through the dotfiles against local bare remotes."""
from __future__ import annotations

import os
import subprocess
from functools import cache
from itertools import product
from json import dumps
from pathlib import Path
from typing import override

from bounded_launch import ROOT, BoundedTestCase, write_executable
from test_jj_lock_shim import real_binary, real_jj


@cache
def tool_path() -> str:
    return os.pathsep.join([str(ROOT / "shims"), str(real_binary("git").parent),
                            str(real_jj().parent), str(real_binary("gitleaks").parent), os.defpath])


class PrivateNamesPushTest(BoundedTestCase):
    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    remote: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    repo: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    rules: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        (self.home / ".dotfiles").symlink_to(ROOT, target_is_directory=True)
        (self.home / ".gitconfig").symlink_to(ROOT / ".gitconfig")
        jj_config = self.root / "jj.toml"
        _ = jj_config.write_text('[user]\nname = "Fixture"\nemail = "fixture@example.com"\n', encoding="utf-8")
        self.env = {
            "PATH": tool_path(),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.com",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.com",
            "JJ_CONFIG": str(jj_config),
        }
        self.remote = self.root / "github.com" / "cybermonklabs" / "legion.git"
        self.repo = self.root / "work"
        _ = self.ok(
            "bash", "-ec",
            'git init -q --bare "$1"\n'
            + 'git clone -q "$1" "$2"\n'
            + 'git -C "$2" remote set-url origin https://github.com/cybermonklabs/legion.git\n'
            + 'git -C "$2" remote set-url --push origin "$1"',
            "init-push-fixture", str(self.remote), str(self.repo),
        )
        self.rules = self.xdg / "gitleaks" / "private-names.toml"

    def run_command(self, *args: str) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            list(args), cwd=self.repo if self.repo.exists() else self.root, env=self.env, text=True
        )
        return result

    def ok(self, *args: str) -> str:
        result = self.run_command(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def install_rules(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text('[[rules]]\nid = "fixture-private-name"\nregex = "zebracorn-fixture"\n', encoding="utf-8")

    def commit(self, text: str, *, amend: bool = False) -> str:
        _ = (self.repo / "note").write_text(text + "\n", encoding="utf-8")
        return self.ok(
            "bash", "-ec",
            'git add note\n'
            + 'git -c commit.gpgSign=false commit -qm "Add note" "$@"\n'
            + 'git rev-parse HEAD',
            "commit-push-fixture", *(["--amend"] if amend else []),
        )

    def assert_remote_tip(self, commit: str, name: str = "main") -> None:
        self.assertEqual(self.ok("git", f"--git-dir={self.remote}", "rev-parse", f"refs/heads/{name}"), commit)

    def assert_remote_absent(self, name: str = "main") -> None:
        result = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", f"refs/heads/{name}")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))

    def test_the_registered_hook_guards_all_legion_url_forms(self) -> None:
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())
        schemes = ("https://github.com/", "git@github.com:", "ssh://git@github.com/",
                   "ssh://git@ssh.github.com:443/")
        ordinary = tuple(f"{scheme}{owner}/legion{suffix}" for scheme, owner, suffix in
                         product(schemes, ("cybermonklabs", "sjawhar"), ("", ".git")))
        alternatives = ("https://x-access-token:fixture@github.com/cybermonklabs/legion.git",
                        "https://fixture@github.com/cybermonklabs/legion",
                        "git@github.com:CyberMonkLabs/Legion.GIT",
                        "https://github.com/cybermonklabs/legion/",
                        "https://github.com/sjawhar/legion.git/",
                        "ssh://github.com/cybermonklabs/legion.git",
                        "ssh://fixture@github.com:22/sjawhar/legion",
                        "ssh://ssh.github.com/sjawhar/legion.git",
                        "git://github.com/cybermonklabs/legion.git",
                        "http://github.com/sjawhar/legion",
                        "HTTPS://GITHUB.COM:443/sjawhar/Legion/")
        # Probe the registered hook directly so no URL opens a network connection.
        _ = self.ok(
            "bash", "-ec",
            'rules=$1; shift\n'
            + 'for url in "$@"; do\n'
            + '    if output=$(git hook run pre-push -- origin "$url" 2>&1) ||\n'
            + '        [[ "$output" != *"no rules file at $rules"* ]]; then\n'
            + '        printf "Expected the missing-rules refusal for %s, got:\\n%s\\n" "$url" "$output" >&2\n'
            + '        exit 1\n'
            + '    fi\n'
            + 'done',
            "guarded-urls", str(self.rules), *ordinary, *alternatives,
        )

    def test_unreadable_rules_diagnostic_does_not_echo_url_credentials(self) -> None:
        refused = self.run_command(
            "git", "hook", "run", "pre-push", "--", "origin",
            "https://fixture-user:fixture-password@gitHub.com/cybermonklabs/legion.git",
        )
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(str(self.rules), refused.stderr)
        self.assertNotIn("fixture-password", refused.stderr)

    def test_push_to_a_different_local_path_succeeds_without_rules(self) -> None:
        self.remote = self.root / "mirror" / "legion.git"
        _ = self.ok("git", "init", "--bare", str(self.remote))
        _ = self.ok("git", "remote", "set-url", "origin", str(self.remote))
        _ = self.ok("git", "config", "--unset", "remote.origin.pushurl")
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())
        tip = self.commit("clean")
        _ = self.ok("git", "push", "origin", "main")
        self.assert_remote_tip(tip)

    def test_registered_hook_does_not_scan_another_push_url(self) -> None:
        for url in ("https://notgithub.com/cybermonklabs/legion.git",
                    "https://example.invalid/github.com/cybermonklabs/legion.git",
                    "https://github.com/cybermonklabs/legion-fork.git"):
            with self.subTest(url=url):
                _ = self.ok("git", "hook", "run", "pre-push", "--", "origin", url)
        guarded = self.run_command("git", "hook", "run", "pre-push", "--", "origin", str(self.remote))
        self.assertNotEqual(guarded.returncode, 0, guarded.stdout)
        self.assertIn(str(self.rules), guarded.stderr)

    def test_git_push_by_url_does_not_trust_commits_from_another_remote(self) -> None:
        self.install_rules()
        tip = self.commit("zebracorn-fixture")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "remote", "add", "other", str(other))
        _ = self.ok("git", "push", "other", "main")
        self.assertEqual(self.ok("git", "rev-parse", "refs/remotes/other/main"), tip)

        refused = self.run_command("git", "push", str(self.remote), "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_git_refuses_private_content_and_pushes_clean_content_with_local_hook(self) -> None:
        self.install_rules()
        _ = write_executable(self.repo / ".git" / "hooks" / "pre-push", "#!/bin/sh\necho 'local pre-push ran' >&2\n")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

        tip = self.commit("clean", amend=True)
        pushed = self.run_command("git", "push", "origin", "main")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIn("local pre-push ran", pushed.stderr)
        self.assert_remote_tip(tip)

    def test_hook_uses_the_installed_config_tree_when_dotfiles_dir_is_stale(self) -> None:
        self.env["DOTFILES_DIR"] = str(self.root / "missing-dotfiles")
        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "push", str(other), "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)

        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(f"no rules file at {self.rules}", refused.stderr)
        self.assert_remote_absent()

    def assert_unavailable_installed_hook_is_scoped(self, *, non_executable: bool) -> None:
        home_dotfiles = self.home / ".dotfiles"
        home_dotfiles.unlink()
        home_dotfiles.mkdir()
        (home_dotfiles / "private-names.gitconfig").symlink_to(ROOT / "private-names.gitconfig")
        hook = home_dotfiles / "scripts" / "private-names-hook"
        if non_executable:
            hook.parent.mkdir()
            _ = hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o644)
            (hook.parent / "private-names-pre-push").symlink_to(ROOT / "scripts" / "private-names-pre-push")
            self.remote = self.remote.rename(self.remote.with_name("LEGION.GIT"))
            _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))

        tip = self.commit("clean")
        other = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(other))
        _ = self.ok("git", "push", str(other), "main")
        self.assertEqual(self.ok("git", f"--git-dir={other}", "rev-parse", "refs/heads/main"), tip)
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(f"cannot execute {hook}", refused.stderr)
        self.assert_remote_absent()

    def test_missing_hook_only_refuses_a_legion_candidate(self) -> None:
        self.assert_unavailable_installed_hook_is_scoped(non_executable=False)

    def test_non_executable_hook_only_refuses_a_legion_candidate(self) -> None:
        self.assert_unavailable_installed_hook_is_scoped(non_executable=True)

    def test_git_refuses_a_line_added_by_a_merge_but_accepts_the_clean_merge(self) -> None:
        self.install_rules()
        _ = self.commit("base")
        _ = self.ok("git", "switch", "-c", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Topic change")
        _ = self.ok("git", "switch", "main")
        _ = self.commit("clean change on main")
        _ = self.ok("git", "push", "origin", "main")
        _ = self.ok("git", "switch", "topic")
        _ = self.ok("git", "-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit", "main")
        clean_merge = self.ok("git", "rev-parse", "HEAD")
        _ = self.commit("zebracorn-fixture", amend=True)
        refused = self.run_command("git", "push", "origin", "topic")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent("topic")

        _ = self.ok("git", "push", "origin", f"{clean_merge}:refs/heads/topic")
        self.assert_remote_tip(clean_merge, "topic")

    def partial_conflicted_merge(self, resolution: str) -> str:
        # Populate many loose-object cache shards so remerge writes into a shard Git has
        # already checked while prefetching the three input trees (Git 2.56's stale cache bug).
        def write_conflicts(side: str) -> None:
            for i in range(50):
                _ = (self.repo / f"conflict-{i}").write_text(f"{side} {i}\n", encoding="utf-8")
            _ = self.ok("git", "add", "-A")

        self.install_rules()
        write_conflicts("base")
        _ = self.commit("base version")
        _ = self.ok("git", "switch", "-c", "topic")
        write_conflicts("topic")
        topic = self.commit("topic version")
        _ = self.ok("git", "switch", "main")
        write_conflicts("main")
        main = self.commit("main version")
        missing_blob = self.ok("git", "rev-parse", "HEAD:note")
        _ = self.ok("git", "push", "origin", "main", "topic")
        self.assert_remote_tip(main)
        self.assert_remote_tip(topic, "topic")

        _ = self.ok("git", "switch", "-c", "merge-probe", "topic")
        merge = self.run_command("git", "merge", "--no-commit", "main")
        self.assertEqual(merge.returncode, 1, merge.stdout + merge.stderr)
        write_conflicts("resolved")
        merge_tip = self.commit(resolution)

        promisor = self.root / "promisor.git"
        _ = self.ok("git", "clone", "--bare", str(self.repo), str(promisor))
        _ = self.ok("git", f"--git-dir={promisor}", "config", "uploadpack.allowFilter", "true")
        partial = self.root / "partial"
        _ = self.ok("git", "clone", "--filter=blob:none", "--no-checkout", promisor.as_uri(), str(partial))
        self.repo = partial
        self.assertEqual(self.ok("git", "config", "--get", "remote.origin.partialclonefilter"), "blob:none")
        self.assertEqual(self.ok("git", "config", "--get", "remote.origin.promisor"), "true")
        _ = self.ok("git", "remote", "add", "guarded", "https://github.com/cybermonklabs/legion.git")
        _ = self.ok("git", "remote", "set-url", "--push", "guarded", str(self.remote))
        _ = self.ok("git", "update-ref", "refs/remotes/guarded/main", main)
        _ = self.ok("git", "update-ref", "refs/remotes/guarded/topic", topic)
        unreadable = self.run_command("git", "--no-lazy-fetch", "cat-file", "-e", missing_blob)
        self.assertNotEqual(unreadable.returncode, 0, unreadable.stdout)
        return merge_tip

    def test_push_with_a_conflict_resolution_from_a_blobless_clone(self) -> None:
        tip = self.partial_conflicted_merge("clean resolution")
        trace_path = self.tmpdir / "packets"
        self.env["GIT_TRACE_PACKET"] = str(trace_path)
        _ = self.ok("git", "push", "guarded", "merge-probe")
        # Committed blobs must be fetched, but every request must be for a real blob.
        wants = self.ok(
            "bash", "-o", "pipefail", "-ec",
            'awk \'/fetch> want / { print $NF }\' "$1" | sort -u | '
            + 'git --git-dir="$2" cat-file --batch-check="%(objecttype)"',
            "check-promisor-wants", str(trace_path), str(self.root / "promisor.git"),
        ).splitlines()
        self.assertTrue(wants, trace_path.read_text(encoding="utf-8"))
        self.assertEqual(set(wants), {"blob"})
        self.assert_remote_tip(tip, "merge-probe")

    def test_push_from_a_blobless_clone_refuses_a_private_name_only_in_the_resolution(self) -> None:
        _ = self.partial_conflicted_merge("zebracorn-fixture")
        refused = self.run_command("git", "push", "guarded", "merge-probe")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stderr)
        self.assert_remote_absent("merge-probe")

    def test_failed_promisor_fetch_during_a_remerge_refuses_the_push(self) -> None:
        _ = self.partial_conflicted_merge("clean resolution")
        _ = self.ok("git", "remote", "set-url", "origin", (self.root / "unreachable.git").as_uri())

        refused = self.run_command("git", "push", "guarded", "merge-probe")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertRegex(refused.stderr, r"fatal: could not fetch .* from promisor remote")
        self.assertIn("nothing was sent", refused.stderr)
        self.assert_remote_absent("merge-probe")

    def test_gitleaks_allow_on_a_private_line_does_not_exempt_it(self) -> None:
        self.install_rules()
        _ = self.commit("zebracorn-fixture # gitleaks:allow")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_binary_diff_attributes_do_not_hide_private_content(self) -> None:
        self.install_rules()
        _ = (self.repo / ".gitattributes").write_text("* -diff\n", encoding="utf-8")
        _ = self.ok("git", "add", ".gitattributes")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_forced_git_color_does_not_hide_private_content(self) -> None:
        self.install_rules()
        _ = self.ok("git", "config", "color.ui", "always")
        _ = self.commit("zebracorn-fixture")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("fixture-private-name", refused.stdout + refused.stderr)
        self.assert_remote_absent()

    def test_unparsable_rules_refuse_a_clean_push(self) -> None:
        self.rules.parent.mkdir()
        _ = self.rules.write_text("[[rules]\n", encoding="utf-8")
        _ = self.commit("clean")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertRegex(refused.stderr, r"(?i)(config|toml)")
        self.assert_remote_absent()

    def test_jj_refuses_private_content_and_pushes_a_clean_bookmark(self) -> None:
        self.remote = self.remote.rename(self.remote.with_name("Legion.GIT"))
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))
        self.install_rules()
        _ = self.commit("zebracorn-fixture")
        _ = self.ok("jj", "git", "init", "--colocate")
        push = ("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
        refused = self.run_command(*push)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assert_remote_absent()

        _ = self.ok("jj", "new", "root()")
        _ = (self.repo / "note").write_text("clean\n", encoding="utf-8")
        _ = self.ok("jj", "commit", "-m", "Add clean note")
        _ = self.ok("jj", "bookmark", "set", "main", "--allow-backwards", "-r", "@-")
        tip = self.ok("jj", "log", "--no-graph", "-r", "main", "-T", "commit_id")
        _ = self.ok(*push)
        self.assert_remote_tip(tip)

    def test_missing_rules_refuse_the_push_but_explicit_git_no_verify_is_unchanged(self) -> None:
        tip = self.commit("clean")
        refused = self.run_command("git", "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn(str(self.rules), refused.stderr)
        self.assertIn(f"install -D -m 0644 <the deployment's private-names rules file> \"{self.rules}\"",
                      refused.stderr)
        self.assert_remote_absent()
        _ = self.ok("git", "push", "--no-verify", "origin", "main")
        self.assert_remote_tip(tip)

    def test_jj_keeps_hooks_off_for_another_destination_in_a_legion_clone(self) -> None:
        tip = self.commit("clean")
        _ = self.ok("git", "remote", "rename", "origin", "legion")
        self.assertIn("private-names", self.ok("git", "hook", "list", "pre-push").splitlines())

        self.remote = self.root / "other.git"
        _ = self.ok("git", "init", "--bare", str(self.remote))
        _ = self.ok("git", "remote", "add", "origin", "https://github.com/cybermonklabs/legion.git")
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))
        local_hooks = self.root / "hooks"
        _ = write_executable(local_hooks / "pre-push", "#!/bin/sh\necho 'local hook refused this push' >&2\nexit 1\n")
        self.env["FIXTURE_HOOKS"] = str(local_hooks)
        wrapper = write_executable(
            self.root / "git-with-hooks",
            '#!/bin/sh\nexec "$HOME/.dotfiles/shims/git" -c "core.hooksPath=$FIXTURE_HOOKS" "$@"\n',
        )
        refused = self.run_command(str(wrapper), "push", "origin", "main")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("local hook refused this push", refused.stderr)
        self.assert_remote_absent()
        _ = self.ok("git", "config", "hook.reject.event", "pre-push")
        _ = self.ok("git", "config", "hook.reject.command", "false")
        self.assertIn("reject", self.ok("git", "hook", "list", "pre-push").splitlines())
        _ = self.ok("jj", "git", "init", "--colocate")
        _ = self.ok("jj", "--config", f"git.executable-path={dumps(str(wrapper))}",
                    "git", "push", "--remote", "origin", "--bookmark", "main")
        self.assert_remote_tip(tip)
