"""scripts/plugin-pins-follow moves the pi-* plugin pins to their newest releases through one pull
request, tells the owner's proxy when that pull request is green, and merges it only once a code
owner approved its head."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOADER = importlib.machinery.SourceFileLoader("plugin_pins_follow", str(ROOT / "scripts" / "plugin-pins-follow"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
ppf = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(ppf)

HEAD = "a" * 40
OLD_HEAD = "b" * 40
CHECKS = [
    {"name": "install", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},
    {"name": "shard 1 of 5", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},
]


def copy_pin_files() -> Path:
    root = Path(tempfile.mkdtemp())
    for rel in (ppf.PACKAGE, ppf.LOCK, ppf.BUN_LOCK, ppf.SETTINGS, Path(".github/CODEOWNERS")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, root / rel)
    return root


BASE = "c" * 40


def main_blob(path: str) -> str:
    return (ROOT / path).read_text()


def moved_blob(path: str) -> str:
    """The pin file with pi-envoy moved to 999.0.0, as the script writes it."""
    root = copy_pin_files()
    ppf.apply_moves(root, {"@sjawhar/pi-envoy": (ppf.current_pins(root)["@sjawhar/pi-envoy"], "999.0.0")})
    text = (root / path).read_text()
    if path == str(ppf.BUN_LOCK):
        old = ppf.current_pins(copy_pin_files())["@sjawhar/pi-envoy"]
        text = text.replace(f'"@sjawhar/pi-envoy": "{old}"', '"@sjawhar/pi-envoy": "999.0.0"').replace(
            f'"@sjawhar/pi-envoy@{old}"', '"@sjawhar/pi-envoy@999.0.0"')
    return text


class FakeGitHub(ppf.GitHub):
    def __init__(self, pr=None, files=(str(ppf.PACKAGE),), checks=CHECKS, reviews=(), signaled=False, blobs=None,
                 commits=1, parent=BASE, status="modified", mode="100644", dispatched=None, merge_error=None, comments=(), noticed=False):
        super().__init__("sjawhar/dotfiles", "token")
        self.pr, self.files_, self.checks, self.reviews_, self.signaled_ = pr, list(files), list(checks), list(reviews), signaled
        self.blobs = blobs or {}
        self.commits, self.parent, self.status_, self.mode_ = commits, parent, status, mode
        self.runs = dispatched if dispatched is not None else {w: [{"conclusion": "success", "head_branch": ppf.BRANCH, "event": "workflow_dispatch"}] for w in ppf.CI_WORKFLOWS}
        self.writes: list[tuple] = []
        self.merge_error, self.comments_, self.noticed_ = merge_error, list(comments), noticed

    def open_pull(self):
        return self.pr

    def compare(self, head):
        assert head == HEAD
        return {"total_commits": self.commits, "merge_base_commit": {"sha": BASE},
                "commits": [{"sha": HEAD, "parents": [{"sha": self.parent}]}] * self.commits,
                "files": [{"filename": f, "status": self.status_} for f in self.files_]}

    def blob(self, path, ref):
        if ref == BASE:
            return main_blob(path)
        return self.blobs.get(path) or moved_blob(path)

    def mode(self, path, ref):
        return "100644" if ref == BASE else self.mode_

    def dispatched(self, workflow, sha):
        return self.runs.get(workflow, [])

    def check_runs(self, sha):
        return self.checks

    def status(self, sha):
        return {"state": "pending", "total_count": 0}

    def reviews(self, number):
        return self.reviews_

    def signaled(self, number, sha):
        return self.signaled_

    def dispatch(self, workflow, ref, inputs=None):
        self.writes.append(("dispatch", workflow, ref, inputs))

    def merge(self, number, sha, title):
        self.writes.append(("merge", number, sha))
        if self.merge_error:
            raise self.merge_error

    def comment(self, number, text):
        self.writes.append(("comment", number, text))

    def comments(self, number):
        return self.comments_

    def noticed(self, url, head):
        return self.noticed_

    def create_pull(self, title, body):
        self.writes.append(("create", title, body))
        return {"number": 7, "html_url": "https://github.com/sjawhar/dotfiles/pull/7"}

    def edit_pull(self, number, title, body):
        self.writes.append(("edit", number, title))

    def close_pull(self, number):
        self.writes.append(("close", number))


def open_pr(head=HEAD):
    return {"number": 7, "state": "open", "draft": False, "title": "plugins: x", "html_url": "https://github.com/sjawhar/dotfiles/pull/7",
            "head": {"ref": ppf.BRANCH, "sha": head, "repo": {"full_name": "sjawhar/dotfiles"}}, "base": {"ref": "main"}}


def review(login, state, commit=HEAD):
    return {"user": {"login": login}, "state": state, "commit_id": commit}


class MovesTest(unittest.TestCase):
    def test_a_pin_moves_only_up_to_a_stable_release(self):
        current = {"a": "49.2.5", "b": "17.0.10", "c": "52.2.10", "d": "36.2.3"}
        latest = {"a": "49.2.10", "b": "17.0.9", "c": "53.0.0-rc.1", "d": "36.2.3"}
        self.assertEqual(ppf.moves(current, latest), {"a": ("49.2.5", "49.2.10")})

    def test_the_real_pins_are_read_and_moved_in_their_own_lines(self):
        root = copy_pin_files()
        current = ppf.current_pins(root)
        self.assertEqual(set(current), {*ppf.NPM_PLUGINS, ppf.LEGION, ppf.CLAUDE})
        before = {rel: (root / rel).read_text() for rel in (ppf.PACKAGE, ppf.LOCK, ppf.SETTINGS)}
        move = {name: (old, "999.0.0") for name, old in current.items()}
        ppf.apply_moves(root, move)
        self.assertEqual({k: v for k, v in ppf.current_pins(root).items()}, {name: "999.0.0" for name in current})
        deps = json.loads((root / ppf.PACKAGE).read_text())["dependencies"]
        self.assertEqual(deps[ppf.LEGION], ppf.LEGION_URL.format(v="999.0.0"))
        for rel, old_text in before.items():
            new_lines, old_lines = (root / rel).read_text().splitlines(), old_text.splitlines()
            self.assertEqual(len(new_lines), len(old_lines), rel)
            changed = sum(a != b for a, b in zip(old_lines, new_lines))
            expected = {ppf.PACKAGE: 3, ppf.LOCK: 2, ppf.SETTINGS: 1}[rel]  # omp-plugins.lock.json has no pi-legion entry
            self.assertEqual(changed, expected, rel)

    def test_knives_keeps_its_full_sha(self):
        full = '    "@sjawhar/opencode-knives": ["@sjawhar/opencode-knives@github:sjawhar/knives#' + "e" * 40 + '", {}, "x"],'
        short = '    "@sjawhar/opencode-knives": ["@sjawhar/opencode-knives@github:sjawhar/knives#eeeeeee", {}, "x"],'
        self.assertEqual(ppf.keep_knives_sha(f"a\n{full}\nb\n", f"a\n{short}\nc\n"), f"a\n{full}\nc\n")


class PassTest(unittest.TestCase):
    def run_pass(self, gh, latest=None, dry_run=False, pushed=True):
        root = copy_pin_files()
        published = []
        latest = latest if latest is not None else ppf.current_pins(root)
        code = ppf.run_pass(gh, root, latest, install_fn=lambda r: None,
                            publish_fn=lambda r, title, fresh=False: (published.append((title, fresh)), (HEAD, pushed))[1], dry_run=dry_run)
        return code, published

    def newer(self):
        pins = ppf.current_pins(copy_pin_files())
        return dict(pins, **{"@sjawhar/pi-envoy": "999.0.0"})

    def test_a_code_owner_approval_of_the_green_head_merges_it_at_that_head(self):
        gh = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")])
        self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
        self.assertEqual(gh.writes, [("merge", 7, HEAD)])

    def test_a_refused_merge_closes_the_pull_request_opens_a_fresh_one_and_tells_the_proxy_once(self):
        refused = urllib.error.HTTPError("merge", 405, "Pull Request is not mergeable", {}, None)
        gh = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=refused)
        code, published = self.run_pass(gh, self.newer())
        self.assertEqual(code, 0)
        self.assertEqual(published[0][1], True)  # a fresh head even when the pin files did not change
        kinds = [w[0] for w in gh.writes]
        self.assertEqual(kinds[:5], ["merge", "dispatch", "comment", "close", "create"])
        self.assertEqual(gh.writes[1][1:3], (ppf.NOTICE_WORKFLOW, "main"))
        self.assertIn(f"the merge of https://github.com/sjawhar/dotfiles/pull/7 at {HEAD} was refused: HTTP 405", gh.writes[1][3]["text"])
        self.assertIn("HTTP 405", gh.writes[2][2])
        self.assertIn("replaces", gh.writes[4][2])
        self.assertEqual(len([w for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.NOTICE_WORKFLOW]), 1)
        # A pass after a partial failure (notice sent, comment written, close failed) repeats only the close.
        marker = f"<!-- plugin-pins-follow: merge refused at {HEAD} -->"
        again = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=refused,
                           comments=[{"body": f"x\n\n{marker}"}], noticed=True)
        self.run_pass(again, self.newer())
        self.assertEqual([w[0] for w in again.writes][:3], ["merge", "close", "create"])
        self.assertNotIn(ppf.NOTICE_WORKFLOW, [w[1] for w in again.writes if w[0] == "dispatch"])

    def test_a_lost_merge_answer_closes_nothing(self):
        for error in (urllib.error.URLError("timed out"), urllib.error.HTTPError("merge", 502, "Bad Gateway", {}, None),
                      urllib.error.HTTPError("merge", 409, "Head branch was modified", {}, None)):
            gh = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=error)
            with self.assertRaises(urllib.error.URLError):
                self.run_pass(gh, self.newer())
            self.assertEqual([w[0] for w in gh.writes], ["merge"])

    def test_a_green_head_without_a_code_owner_approval_tells_the_proxy_once(self):
        for reviews in ([], [review("someone", "APPROVED")], [review("sjawhar", "APPROVED", OLD_HEAD)],
                        [review("sjawhar", "APPROVED"), review("sjawhar", "CHANGES_REQUESTED")]):
            gh = FakeGitHub(pr=open_pr(), reviews=reviews)
            self.run_pass(gh)
            self.assertIn(("dispatch", ppf.READY_WORKFLOW, "main", {"pull_request": "7", "head": HEAD}), gh.writes, reviews)
            self.assertNotIn("merge", [w[0] for w in gh.writes])
        told = FakeGitHub(pr=open_pr(), signaled=True)
        self.run_pass(told)
        self.assertEqual([w for w in told.writes if w[0] == "dispatch"], [])

    def test_a_pull_request_that_changes_more_or_is_not_green_gets_neither(self):
        for gh in (FakeGitHub(pr=open_pr(), files=[str(ppf.PACKAGE), "scripts/x"], reviews=[review("sjawhar", "APPROVED")]),
                   FakeGitHub(pr=open_pr(), checks=[dict(CHECKS[0], conclusion="failure")], reviews=[review("sjawhar", "APPROVED")]),
                   FakeGitHub(pr=open_pr(), checks=[dict(CHECKS[0], app={"slug": "other"})], reviews=[review("sjawhar", "APPROVED")]),
                   FakeGitHub(pr=open_pr(), checks=CHECKS + [{"name": "shard 2 of 5", "status": "in_progress", "conclusion": None}]),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], commits=2),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], parent="d" * 40),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], status="renamed"),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], mode="100755"),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")],
                              blobs={str(ppf.PACKAGE): moved_blob(str(ppf.PACKAGE)).replace('"dependencies"', '"scripts": {"postinstall": "x"},\n  "dependencies"')}),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")],
                              dispatched={w: [] for w in ppf.CI_WORKFLOWS[1:]} | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "success"}]})):
            self.run_pass(gh)
            self.assertEqual([w for w in gh.writes if w[0] in ("merge", "dispatch")], [])

    def test_a_newer_release_opens_the_pull_request_and_starts_its_checks(self):
        gh = FakeGitHub(dispatched={})
        code, published = self.run_pass(gh, self.newer())
        self.assertEqual(code, 0)
        self.assertEqual(len(published), 1)
        self.assertIn("pi-envoy 999.0.0", published[0][0])
        self.assertEqual(gh.writes[0][0], "create")
        self.assertEqual([w[1] for w in gh.writes[1:]], list(ppf.CI_WORKFLOWS))
        self.assertTrue(all(w[2] == ppf.BRANCH for w in gh.writes[1:]))

    def test_a_pass_after_a_partial_publish_opens_the_pull_request_and_starts_the_missing_checks(self):
        half = FakeGitHub(dispatched={ppf.CI_WORKFLOWS[0]: [{"conclusion": "success"}]})
        self.run_pass(half, self.newer(), pushed=False)
        self.assertEqual(half.writes[0][0], "create")
        self.assertEqual([w[1] for w in half.writes[1:]], list(ppf.CI_WORKFLOWS[1:]))

    def test_a_successful_run_after_a_cancelled_one_replaces_its_checks(self):
        retried = {w: [{"conclusion": "success", "run_number": 1, "check_suite_id": 21}] for w in ppf.CI_WORKFLOWS}
        retried[ppf.CI_WORKFLOWS[0]] = [{"conclusion": "cancelled", "run_number": 1, "check_suite_id": 11},
                                        {"conclusion": "success", "run_number": 2, "check_suite_id": 12}]
        checks = [dict(CHECKS[0], check_suite={"id": 12}),
                  {"name": "install", "status": "completed", "conclusion": "cancelled", "check_suite": {"id": 11}}]
        gh = FakeGitHub(pr=open_pr(), dispatched=retried, checks=checks)
        self.run_pass(gh)
        self.assertIn(("dispatch", ppf.READY_WORKFLOW, "main", {"pull_request": "7", "head": HEAD}), gh.writes)
        failed_again = dict(retried, **{ppf.CI_WORKFLOWS[0]: list(reversed(retried[ppf.CI_WORKFLOWS[0]]))})
        failed_again[ppf.CI_WORKFLOWS[0]][1] = dict(failed_again[ppf.CI_WORKFLOWS[0]][1], run_number=3)
        gh = FakeGitHub(pr=open_pr(), dispatched=failed_again, checks=checks)
        self.run_pass(gh)
        self.assertEqual([w for w in gh.writes if w[0] == "dispatch"], [])

    def test_a_cancelled_check_starts_again_and_a_failed_one_stays(self):
        gh = FakeGitHub(dispatched={w: [{"conclusion": "success"}] for w in ppf.CI_WORKFLOWS[2:]}
                        | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "cancelled"}], ppf.CI_WORKFLOWS[1]: [{"conclusion": "failure"}]})
        self.assertEqual(ppf.start_checks(gh, HEAD), [ppf.CI_WORKFLOWS[0]])

    def test_an_open_pull_request_from_the_branch_into_another_base_stops_the_pass(self):
        gh = FakeGitHub()
        gh.call = lambda method, path, body=None: [dict(open_pr(), base={"ref": "release"})]
        with self.assertRaises(ValueError):
            ppf.GitHub.open_pull(gh)

    def test_the_real_moved_pin_files_pass_the_pin_check_and_other_changes_do_not(self):
        for path in sorted(ppf.PIN_FILES):
            self.assertIsNone(ppf.pins_only(path, main_blob(path), moved_blob(path)), path)
        lock = main_blob(str(ppf.BUN_LOCK))
        other = next(k for k in ppf.bun_packages(lock) if k not in ppf.MOVED)
        line = ppf.bun_packages(lock)[other]
        self.assertIsNotNone(ppf.pins_only(str(ppf.BUN_LOCK), lock, lock.replace(line, line + " ")))
        settings = main_blob(str(ppf.SETTINGS))
        self.assertIsNotNone(ppf.pins_only(str(ppf.SETTINGS), settings, settings.replace('"hooks"', '"hookz"', 1)))
        package = main_blob(str(ppf.PACKAGE))
        legion = json.loads(package)["dependencies"][ppf.LEGION]
        self.assertIsNotNone(ppf.pins_only(str(ppf.PACKAGE), package, package.replace(legion, "https://example.invalid/sjawhar-pi-legion-99.0.0.tgz")))
        envoy = ppf.current_pins(copy_pin_files())["@sjawhar/pi-envoy"]
        self.assertIsNotNone(ppf.pins_only(str(ppf.PACKAGE), package, package.replace(f'"@sjawhar/pi-envoy": "{envoy}"', '"@sjawhar/pi-envoy": "1.0.0"')))
        claude = ppf.current_pins(copy_pin_files())[ppf.CLAUDE]
        self.assertIsNotNone(ppf.pins_only(str(ppf.SETTINGS), settings, settings.replace(f'"version": "{claude}"', '"version": "latest"', 1)))

    def test_no_newer_release_closes_a_stale_pull_request_and_a_dry_run_writes_nothing(self):
        gh = FakeGitHub(pr=open_pr(), checks=[])
        self.run_pass(gh)
        self.assertEqual(gh.writes, [("close", 7)])
        dry = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")])
        self.assertEqual(self.run_pass(dry, self.newer(), dry_run=True), (0, []))
        self.assertEqual(dry.writes, [])


class PublishTest(unittest.TestCase):
    def repo(self, reject: bool) -> Path:
        base = Path(tempfile.mkdtemp())
        origin, work = base / "origin.git", base / "work"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        if reject:
            hook = origin / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n")
            hook.chmod(0o755)
        root = copy_pin_files()
        shutil.copytree(root, work)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "main"], ["remote", "add", "origin", str(origin)]):
            subprocess.run(["git", *args], cwd=work, check=True, env=env)
        (work / ppf.PACKAGE).write_text((work / ppf.PACKAGE).read_text().replace('"dependencies": {', '"dependencies": {', 1) + "\n")
        return work

    def test_a_push_sends_the_token_by_the_environment_and_a_failure_does_not_print_it(self):
        token = "ghs_not-a-real-token"
        encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        old = os.environ.get("GH_TOKEN"), os.environ["PATH"]
        os.environ["GH_TOKEN"] = token
        # A git on PATH that records its arguments, which any process on the machine can read.
        wrapper, log = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()) / "argv"
        (wrapper / "git").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{shutil.which("git")}" "$@"\n')
        (wrapper / "git").chmod(0o755)
        os.environ["PATH"] = f"{wrapper}{os.pathsep}{old[1]}"
        try:
            work = self.repo(reject=False)
            head, pushed = ppf.publish(work, "plugins: x (plugin-pins-follow)")
            self.assertTrue(pushed)
            self.assertEqual(subprocess.run(["git", "ls-remote", "origin", f"refs/heads/{ppf.BRANCH}"], cwd=work,
                                            capture_output=True, text=True).stdout.split()[0], head)
            self.assertEqual(ppf.publish(work, "plugins: x (plugin-pins-follow)"), (head, False))
            with self.assertRaises(ValueError) as failure:
                ppf.publish(self.repo(reject=True), "plugins: x (plugin-pins-follow)")
            self.assertNotIn(token, str(failure.exception))
            self.assertNotIn(encoded, str(failure.exception))
            self.assertNotIn(encoded, subprocess.run(["git", "config", "--list"], cwd=work, capture_output=True, text=True).stdout)
            self.assertIn("push", log.read_text())
            self.assertNotIn(encoded, log.read_text())
        finally:
            os.environ["PATH"] = old[1]
            if old[0] is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = old[0]
