"""scripts/plugin-pins-follow moves the pi-* plugin pins to their newest releases through one pull
request, tells the owner's proxy when that pull request is green, and merges it only once a code
owner approved its head."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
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


SCRATCH = tempfile.TemporaryDirectory()  # each test's copies go in it; it is removed when the tests end


def copy_pin_files() -> Path:
    root = Path(tempfile.mkdtemp(dir=SCRATCH.name))
    for rel in (ppf.PACKAGE, ppf.LOCK, ppf.BUN_LOCK, ppf.SETTINGS, Path(".github/CODEOWNERS")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, root / rel)
    return root


BASE = "c" * 40


def now(ago: timedelta = timedelta(0)) -> str:
    """A time as GitHub writes it, ago before now."""
    return (datetime.now(timezone.utc) - ago).strftime("%Y-%m-%dT%H:%M:%SZ")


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
                 commits=1, parent=BASE, status="modified", mode="100644", dispatched=None, merge_error=None, comments=(),
                 notices=(), create_error=None, pulls=None, helpers=(), branch=None, close_error=None):
        super().__init__("sjawhar/dotfiles", "token")
        self.pr, self.files_, self.checks, self.reviews_, self.signaled_ = pr, list(files), list(checks), list(reviews), signaled
        self.blobs = blobs or {}
        self.commits, self.parent, self.status_, self.mode_ = commits, parent, status, mode
        self.runs = dispatched if dispatched is not None else {w: [{"conclusion": "success", "head_branch": ppf.BRANCH, "event": "workflow_dispatch"}] for w in ppf.CI_WORKFLOWS}
        self.writes: list[tuple] = []
        self.merge_error, self.comments_, self.create_error, self.close_error = merge_error, list(comments), create_error, close_error
        self.notices = list(notices)  # (text, created_at) of the plugin-pins-notice runs of main, oldest first
        self.pulls = list(pulls) if pulls is not None else [pr]  # open_pull's answers in order; the last one repeats
        self.helpers = set(helpers)  # the check suites of this repository's plugin-pins-* runs at the head
        self.branch = branch  # the head of plugin-pins/follow when no pull request is open; None: no branch
        self.reads: list[str] = []  # the order of the reads judge makes of the head's checks

    def open_pull(self):
        return self.pulls.pop(0) if len(self.pulls) > 1 else self.pulls[0]

    def branch_head(self):
        return self.branch

    def commit_message(self, sha):
        assert sha in (HEAD, OLD_HEAD)
        return "plugins: pi-envoy 999.0.0 (plugin-pins-follow)\n\nThe newest releases."

    def helper_suites(self, head):
        self.reads.append("helper_suites")
        return self.helpers

    def compare(self, head):
        assert head in (HEAD, OLD_HEAD)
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
        self.reads.append("dispatched")
        return self.runs.get(workflow, [])

    def check_runs(self, sha):
        self.reads.append("check_runs")
        return self.checks

    def status(self, sha):
        return {"state": "pending", "total_count": 0}

    def reviews(self, number):
        return self.reviews_

    def signaled(self, number, sha, since=""):
        """signaled: when the last ready run for the head started (True: now; False: never)."""
        at = now() if self.signaled_ is True else self.signaled_
        return bool(at) and at >= since

    def dispatch(self, workflow, ref, inputs=None):
        self.writes.append(("dispatch", workflow, ref, inputs))
        if workflow == ppf.NOTICE_WORKFLOW and ref == "main":
            self.notices.append(((inputs or {})["text"], now()))

    def merge(self, number, sha, title):
        self.writes.append(("merge", number, sha))
        if self.merge_error:
            raise self.merge_error

    def comment(self, number, text):
        self.writes.append(("comment", number, text))

    def comments(self, number):
        return self.comments_

    def pages(self, path, key=None):
        """The runs of plugin-pins-notice.yml, with the run title its run-name makes of the text."""
        assert path.startswith(f"/actions/workflows/{ppf.NOTICE_WORKFLOW}/runs?") and key == "workflow_runs", path
        return [{"display_title": f"plugin pins notice: {text}", "head_branch": "main", "event": "workflow_dispatch",
                 "created_at": created} for text, created in reversed(self.notices)]

    def create_pull(self, title, body):
        self.writes.append(("create", title, body))
        if self.create_error:
            raise self.create_error
        if self.pulls[0]:  # GitHub opens one pull request per branch
            raise urllib.error.HTTPError("create", 422, "A pull request already exists", {}, None)
        return {"number": 7, "html_url": "https://github.com/sjawhar/dotfiles/pull/7"}

    def edit_pull(self, number, title, body):
        self.writes.append(("edit", number, title))

    def close_pull(self, number):
        self.writes.append(("close", number))
        if self.close_error:
            raise self.close_error
        self.pulls = [None]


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
    def run_pass(self, gh, latest=None, dry_run=False, pushed=True, head=HEAD, before_push=None, install=None):
        root = copy_pin_files()
        published = []
        self.over: list = []  # the head each publish may replace, as the pass judged it
        latest = latest if latest is not None else ppf.current_pins(root)

        def publish(r, message, fresh=False, over=None, stays=None):
            """As ppf.publish: the git work (before_push), then the last check (stays), then the push."""
            if before_push:
                before_push()  # what happens between the pass's last read and its push
            if stays and (why := stays()):
                raise ppf.Kept(why)
            published.append((message, fresh))
            self.over.append(over)
            return head, pushed

        code = ppf.run_pass(gh, root, latest, install_fn=install or (lambda r: None), publish_fn=publish, dry_run=dry_run)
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
                           comments=[{"body": f"x\n\n{marker}"}], notices=gh.notices)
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

    def test_a_refused_merge_keeps_its_pull_request_open_until_the_replacement_is_pushed(self):
        """An install that fails after the refusal leaves the pull request open, so the next pass finds the
        merge refused again and replaces the head; it never opens a pull request at the refused head."""
        refused = urllib.error.HTTPError("merge", 405, "Pull Request is not mergeable", {}, None)
        gh = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=refused)

        def broken(root):
            raise subprocess.CalledProcessError(1, ["bun", "install"])

        with self.assertRaises(subprocess.CalledProcessError):
            self.run_pass(gh, self.newer(), install=broken)
        self.assertEqual([w[0] for w in gh.writes], ["merge", "dispatch", "comment"])
        comments = [{"body": w[2]} for w in gh.writes if w[0] == "comment"]
        again = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=refused, comments=comments, notices=gh.notices)
        code, published = self.run_pass(again, self.newer())
        self.assertEqual((code, [fresh for _, fresh in published], self.over), (0, [True], [HEAD]))
        self.assertEqual([w[0] for w in again.writes][:3], ["merge", "close", "create"])

    def test_a_close_that_fails_after_the_push_is_done_by_the_next_pass(self):
        """The pull request whose merge was refused now shows the fresh head. The refusal's marker, at the
        refused head, tells the next pass to close it and open a new one for that head."""
        refused = urllib.error.HTTPError("merge", 405, "Pull Request is not mergeable", {}, None)
        lost = urllib.error.HTTPError("close", 502, "Bad Gateway", {}, None)
        gh = FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "APPROVED")], merge_error=refused, close_error=lost)
        with self.assertRaises(urllib.error.HTTPError):
            self.run_pass(gh, self.newer(), head=OLD_HEAD)  # pushes OLD_HEAD over the refused HEAD, then the close fails
        self.assertEqual(([w[0] for w in gh.writes], self.over), (["merge", "dispatch", "comment", "close"], [HEAD]))
        comments = [{"body": w[2]} for w in gh.writes if w[0] == "comment"]
        again = FakeGitHub(pr=open_pr(OLD_HEAD), branch=OLD_HEAD, comments=comments, notices=gh.notices, dispatched={})
        self.assertEqual(self.run_pass(again, self.newer()), (0, []))  # the fresh head's checks have not run: it stays
        self.assertEqual(again.writes[0], ("close", 7))
        created = [w for w in again.writes if w[0] == "create"]
        self.assertEqual([w[1] for w in created], ["plugins: pi-envoy 999.0.0 (plugin-pins-follow)"])
        self.assertIn(f"was refused at {HEAD}", created[0][2])
        self.assertEqual([w[1] for w in again.writes if w[0] == "dispatch"], list(ppf.CI_WORKFLOWS))
        self.assertNotIn("merge", [w[0] for w in again.writes])

    def test_a_green_head_without_a_code_owner_approval_tells_the_proxy_once(self):
        for reviews in ([], [review("someone", "APPROVED")], [review("sjawhar", "APPROVED", OLD_HEAD)],
                        [review("sjawhar", "CHANGES_REQUESTED", OLD_HEAD)]):
            gh = FakeGitHub(pr=open_pr(), reviews=reviews)
            self.run_pass(gh)
            self.assertIn(("dispatch", ppf.READY_WORKFLOW, "main", {"pull_request": "7", "head": HEAD}), gh.writes, reviews)
            self.assertNotIn("merge", [w[0] for w in gh.writes])
        told = FakeGitHub(pr=open_pr(), signaled=True)
        self.run_pass(told)
        self.assertEqual([w for w in told.writes if w[0] == "dispatch"], [])

    def test_a_green_head_that_waits_for_approval_is_signaled_again_each_hour(self):
        """An approval that never came (the owner's proxy missed the ready run, or acted on it and failed)
        is asked for again: no newer release replaces a green head."""
        for last, asked in ((now(timedelta(days=90)), 1), (now(timedelta(minutes=10)), 0)):
            gh = FakeGitHub(pr=open_pr(), signaled=last)
            self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
            self.assertEqual(len([w for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.READY_WORKFLOW]), asked, last)
        gh = ppf.GitHub("sjawhar/dotfiles", "token")
        runs = [{"display_title": f"plugin pins ready: https://github.com/sjawhar/dotfiles/pull/7 at {HEAD}", "head_branch": "main",
                 "event": "workflow_dispatch", "conclusion": "success", "created_at": now(timedelta(days=90))}]
        gh.call = lambda method, path, body=None: {"workflow_runs": runs}
        self.assertEqual((gh.signaled(7, HEAD), gh.signaled(7, HEAD, now(ppf.ASK_AGAIN))), (True, False))

    def test_judge_tells_a_head_whose_checks_run_from_one_whose_check_failed(self):
        owners = {"sjawhar"}
        running = {"name": "shard 2 of 5", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}
        others = {w: [{"conclusion": "success"}] for w in ppf.CI_WORKFLOWS[1:]}
        pending = (FakeGitHub(checks=CHECKS + [running]),
                   FakeGitHub(dispatched=others | {ppf.CI_WORKFLOWS[0]: [{"status": "in_progress", "conclusion": None}]}),
                   FakeGitHub(dispatched=others),  # not started yet: start_checks starts it
                   FakeGitHub(dispatched=others | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "cancelled"}]}))  # start_checks starts it again
        for gh in pending:
            self.assertEqual(ppf.judge(gh, open_pr(), owners).state, ppf.State.PENDING, gh.runs)
        failed = (FakeGitHub(checks=CHECKS + [running, dict(CHECKS[1], name="shard 3 of 5", conclusion="failure")]),
                  FakeGitHub(dispatched=others | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "failure"}]}),
                  FakeGitHub(dispatched=others | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "cancelled"}] * 3}),  # retried enough
                  FakeGitHub(files=[str(ppf.PACKAGE), "scripts/x"]),
                  FakeGitHub(reviews=[review("sjawhar", "APPROVED"), review("sjawhar", "CHANGES_REQUESTED")]))
        for gh in failed:
            self.assertEqual(ppf.judge(gh, open_pr(), owners).state, ppf.State.FAILED, gh.runs)
        for reviews, approved in (([], False), ([review("sjawhar", "APPROVED")], True)):
            verdict = ppf.judge(FakeGitHub(reviews=reviews), open_pr(), owners)
            self.assertEqual((verdict.state, verdict.approved), (ppf.State.GREEN, approved))

    def test_a_head_whose_checks_run_or_that_waits_for_approval_stays_when_a_newer_release_exists(self):
        running = {"name": "shard 2 of 5", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}
        unstarted = FakeGitHub(pr=open_pr(), dispatched={w: [{"conclusion": "success"}] for w in ppf.CI_WORKFLOWS[1:]})
        waiting = FakeGitHub(pr=open_pr())
        for gh in (FakeGitHub(pr=open_pr(), checks=CHECKS + [running]), unstarted, waiting):
            self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
            self.assertEqual([w for w in gh.writes if w[0] in ("edit", "create", "close", "merge")], [])
        self.assertIn(("dispatch", ppf.CI_WORKFLOWS[0], ppf.BRANCH, None), unstarted.writes)  # the kept head still gets its checks
        self.assertIn(("dispatch", ppf.READY_WORKFLOW, "main", {"pull_request": "7", "head": HEAD}), waiting.writes)

    def test_a_head_whose_check_failed_is_replaced_by_the_newer_release(self):
        for gh in (FakeGitHub(pr=open_pr(), checks=[CHECKS[0], dict(CHECKS[1], conclusion="failure")]),
                   FakeGitHub(pr=open_pr(), dispatched={w: [{"conclusion": "success"}] for w in ppf.CI_WORKFLOWS[1:]}
                              | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "failure"}]}),
                   FakeGitHub(pr=open_pr(), reviews=[review("sjawhar", "CHANGES_REQUESTED")])):
            code, published = self.run_pass(gh, self.newer())
            self.assertEqual(code, 0)
            self.assertEqual(len(published), 1)
            self.assertIn("pi-envoy 999.0.0", published[0][0])
            self.assertIn(("edit", 7), [w[:2] for w in gh.writes])
            self.assertEqual([w for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.READY_WORKFLOW], [])

    def test_a_failed_head_whose_check_passes_on_a_rerun_before_the_push_stays(self):
        """A rerun keeps the head's sha, so the push lease cannot see it: the last step before the push
        judges a failed head again. The rerun here ends during the install, or during publish's git work."""
        failed = [CHECKS[0], dict(CHECKS[1], conclusion="failure")]
        for when in ("install", "git work"):
            for gh in (FakeGitHub(pr=open_pr(), checks=failed), FakeGitHub(branch=HEAD, checks=failed)):
                rerun = lambda root=None, gh=gh: setattr(gh, "checks", list(CHECKS))
                code, published = (self.run_pass(gh, self.newer(), install=rerun) if when == "install"
                                   else self.run_pass(gh, self.newer(), before_push=rerun))
                self.assertEqual((code, published), (0, []), when)
                self.assertEqual([w[0] for w in gh.writes if w[0] in ("edit", "create", "close", "merge")], [], when)

    def test_a_refused_pull_request_create_asks_the_proxy_to_open_it_once_per_head(self):
        forbidden = urllib.error.HTTPError("create", 403, "Forbidden", {}, None)
        gh = FakeGitHub(dispatched={}, create_error=forbidden)
        code, published = self.run_pass(gh, self.newer())
        self.assertEqual(code, 0)
        title, body = ppf.describe(ppf.moves(ppf.current_pins(copy_pin_files()), self.newer()))
        self.assertEqual(published, [(f"{title}\n\n{body}", False)])  # the notice points to the head commit's message
        notices = lambda: [w[3]["text"] for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.NOTICE_WORKFLOW]
        self.assertEqual(len(notices()), 1)
        for part in (f"from {ppf.BRANCH} at {HEAD}", "HTTP 403", "head commit's message"):
            self.assertIn(part, notices()[0])
        self.assertEqual([w[1] for w in gh.writes if w[0] == "dispatch" and w[1] != ppf.NOTICE_WORKFLOW], list(ppf.CI_WORKFLOWS))
        self.assertEqual(self.run_pass(gh, self.newer(), pushed=False)[0], 0)  # the same head: no second notice
        self.assertEqual(len(notices()), 1)
        self.assertEqual(self.run_pass(gh, self.newer(), head=OLD_HEAD)[0], 0)  # a new head: one notice for it
        self.assertEqual(len(notices()), 2)
        self.assertIn(f"from {ppf.BRANCH} at {OLD_HEAD}", notices()[1])
        with self.assertRaises(urllib.error.HTTPError):  # any other refusal still fails the run
            self.run_pass(FakeGitHub(create_error=urllib.error.HTTPError("create", 422, "Unprocessable Entity", {}, None)), self.newer())

    def test_a_head_whose_checks_run_or_passed_is_never_pushed_over_pull_request_or_not(self):
        """Opening a pull request moves no branch, so no push lease and no read sees the owner's proxy open
        one between the pass's last read and its push: a pass pushes over no head whose checks run or passed."""
        running = {"name": "shard 2 of 5", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}
        for checks in (CHECKS + [running], CHECKS):
            for opens in ("after the first read", "just before the push"):
                gh = FakeGitHub(pulls=[None, open_pr()] if opens == "after the first read" else [None], branch=HEAD, checks=checks)
                code, published = self.run_pass(gh, self.newer(), before_push=lambda gh=gh: setattr(gh, "pulls", [open_pr()]))
                self.assertEqual((code, published), (0, []), opens)  # no push: the head stays
                self.assertEqual([w[0] for w in gh.writes if w[0] in ("edit", "close", "merge")], [], opens)

    def test_a_head_that_waits_for_its_pull_request_stays_and_the_proxy_is_asked_at_most_hourly(self):
        forbidden = urllib.error.HTTPError("create", 403, "Forbidden", {}, None)
        gh = FakeGitHub(branch=HEAD, dispatched={}, create_error=forbidden)
        self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
        notices = [w[3]["text"] for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.NOTICE_WORKFLOW]
        self.assertEqual(len(notices), 1)
        self.assertIn(f"from {ppf.BRANCH} at {HEAD}", notices[0])
        self.assertIn(("create", "plugins: pi-envoy 999.0.0 (plugin-pins-follow)", "The newest releases."), gh.writes)
        self.assertEqual([w[1] for w in gh.writes if w[0] == "dispatch" and w[1] != ppf.NOTICE_WORKFLOW], list(ppf.CI_WORKFLOWS))
        self.run_pass(gh, self.newer())
        self.assertEqual(len([w for w in gh.writes if w[0] == "dispatch" and w[1] == ppf.NOTICE_WORKFLOW]), 1)
        for age, asked in ((timedelta(minutes=10), 0), (timedelta(hours=2), 1)):
            when = now(age)
            again = FakeGitHub(branch=HEAD, create_error=forbidden, notices=[(notices[0], when)])
            self.run_pass(again, self.newer())
            self.assertEqual(len([w for w in again.writes if w[0] == "dispatch" and w[1] == ppf.NOTICE_WORKFLOW]), asked, age)

    def test_a_head_is_replaced_when_its_check_failed_or_main_holds_its_pins(self):
        same = {path: main_blob(path) for path in ppf.PIN_FILES}
        for gh in (FakeGitHub(branch=HEAD, checks=[CHECKS[0], dict(CHECKS[1], conclusion="failure")]),
                   FakeGitHub(branch=HEAD, blobs=same)):
            code, published = self.run_pass(gh, self.newer())
            self.assertEqual((code, len(published), self.over), (0, 1, [HEAD]))  # it may replace only the head it judged
            self.assertEqual([w[0] for w in gh.writes if w[0] == "create"], ["create"])
        held = FakeGitHub(pr=open_pr(), blobs=same)
        code, published = self.run_pass(held, self.newer())
        self.assertEqual((code, len(published)), (0, 1))
        self.assertIn(("edit", 7), [w[:2] for w in held.writes])
        self.assertEqual([w for w in held.writes if w[0] == "dispatch" and w[1] == ppf.READY_WORKFLOW], [])

    def test_a_create_that_finds_the_pull_request_open_starts_its_checks(self):
        """With no branch the pass pushes a first head, and the owner's proxy may open its pull request before the pass does."""
        exists = urllib.error.HTTPError("create", 422, "Unprocessable Entity", {}, None)
        gh = FakeGitHub(pulls=[None, open_pr()], dispatched={}, create_error=exists)
        code, published = self.run_pass(gh, self.newer())
        self.assertEqual((code, len(published), self.over), (0, 1, [None]))
        self.assertIn(("edit", 7), [w[:2] for w in gh.writes])  # the pushed head's title and body
        self.assertEqual([w[1] for w in gh.writes if w[0] == "dispatch"], list(ppf.CI_WORKFLOWS))

    def test_the_checks_of_the_pass_own_workflows_do_not_judge_the_head(self):
        """plugin-pins-wake runs on a review, so its check lands on the head it wakes a pass for."""
        for status, conclusion in (("in_progress", None), ("completed", "failure")):
            wake = {"name": "wake", "status": status, "conclusion": conclusion, "app": {"slug": "github-actions"}, "check_suite": {"id": 99}}
            gh = FakeGitHub(pr=open_pr(), checks=CHECKS + [wake], reviews=[review("sjawhar", "APPROVED")], helpers={99})
            self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
            self.assertEqual(gh.writes, [("merge", 7, HEAD)])
        gh = ppf.GitHub("sjawhar/dotfiles", "token")
        asked = []
        runs = [{"path": ".github/workflows/plugin-pins-wake.yml", "check_suite_id": 99},
                {"path": ".github/workflows/omp-plugins-install.yml", "check_suite_id": 12}]
        gh.call = lambda method, path, body=None: (asked.append(path), {"workflow_runs": runs})[1]
        self.assertEqual(gh.helper_suites(HEAD), {99})
        self.assertTrue(asked[0].startswith(f"/actions/runs?head_sha={HEAD}&"), asked)

    def test_judge_reads_the_check_runs_before_it_sorts_out_their_suites(self):
        """A wake run that starts while judge reads the head has its check run in the list only if it
        started before that read; its suite then shows in the workflow runs read after it."""
        wake = {"name": "wake", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}, "check_suite": {"id": 99}}

        class WakeStarts(FakeGitHub):
            def check_runs(self, sha):
                self.helpers.add(99)  # its workflow run exists from now on
                return super().check_runs(sha) + [wake]

        gh = WakeStarts(reviews=[review("sjawhar", "APPROVED")])
        verdict = ppf.judge(gh, open_pr(), {"sjawhar"})
        self.assertEqual((verdict.state, verdict.approved), (ppf.State.GREEN, True))
        self.assertEqual(gh.reads[0], "check_runs", gh.reads)

    def test_a_cancelled_check_that_starts_again_keeps_the_head(self):
        """GitHub answers both: the cancelled run, and its cancelled check runs in the same check suite."""
        others = {w: [{"conclusion": "success"}] for w in ppf.CI_WORKFLOWS[1:]}
        cancelled = others | {ppf.CI_WORKFLOWS[0]: [{"conclusion": "cancelled", "check_suite_id": 11}]}
        checks = [CHECKS[1], {"name": "install", "status": "completed", "conclusion": "cancelled",
                              "app": {"slug": "github-actions"}, "check_suite": {"id": 11}}]
        self.assertEqual(ppf.judge(FakeGitHub(dispatched=cancelled, checks=checks), open_pr(), {"sjawhar"}).state, ppf.State.PENDING)
        gh = FakeGitHub(pr=open_pr(), dispatched=cancelled, checks=checks)
        self.assertEqual(self.run_pass(gh, self.newer()), (0, []))
        self.assertEqual([w[1] for w in gh.writes if w[0] == "dispatch"], [ppf.CI_WORKFLOWS[0]])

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


class WorkflowTest(unittest.TestCase):
    def test_the_end_of_a_check_run_on_the_branch_wakes_a_pass(self):
        """workflow_run names a workflow by its `name:`; a renamed check workflow would wake nothing."""
        workflows = ROOT / ".github" / "workflows"
        names = []
        for workflow in ppf.CI_WORKFLOWS:
            match = re.search(r"(?m)^name: (\S+)$", (workflows / workflow).read_text())
            assert match, workflow
            names.append(match.group(1))
        follow = (workflows / "plugin-pins-follow.yml").read_text()
        self.assertIn(f"workflows: [{', '.join(names)}]", follow)
        self.assertIn(f"branches: [{ppf.BRANCH}]", follow)
        # The notice's run title, which GitHub.noticed reads, is the text after this prefix.
        self.assertIn('run-name: "plugin pins notice: ${{ inputs.text }}"', (workflows / ppf.NOTICE_WORKFLOW).read_text())

    def test_a_review_of_the_pull_request_starts_a_pass_on_main(self):
        wake = (ROOT / ".github" / "workflows" / "plugin-pins-wake.yml").read_text()
        self.assertIn("pull_request_review:", wake)
        self.assertIn(f"github.event.pull_request.head.ref == '{ppf.BRANCH}'", wake)
        self.assertIn("/actions/workflows/plugin-pins-follow.yml/dispatches", wake)
        self.assertIn("-f ref=main", wake)

    def test_a_pass_builds_on_the_newest_main(self):
        """A pass that waited behind another checks out main as it is when it starts, not the commit that queued it."""
        follow = (ROOT / ".github" / "workflows" / "plugin-pins-follow.yml").read_text()
        job = follow.split("\n  follow:\n", 1)[1]
        self.assertRegex(job, r"uses: actions/checkout@\S+ # v5\n        with:\n          ref: main( #[^\n]*)?\n")


class PublishTest(unittest.TestCase):
    def repo(self, reject: bool) -> Path:
        base = Path(tempfile.mkdtemp(dir=SCRATCH.name))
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
        wrapper, log = Path(tempfile.mkdtemp(dir=SCRATCH.name)), Path(tempfile.mkdtemp(dir=SCRATCH.name)) / "argv"
        (wrapper / "git").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{shutil.which("git")}" "$@"\n')
        (wrapper / "git").chmod(0o755)
        os.environ["PATH"] = f"{wrapper}{os.pathsep}{old[1]}"
        try:
            work = self.repo(reject=False)
            head, pushed = ppf.publish(work, "plugins: x (plugin-pins-follow)")
            self.assertTrue(pushed)
            self.assertEqual(subprocess.run(["git", "ls-remote", "origin", f"refs/heads/{ppf.BRANCH}"], cwd=work,
                                            capture_output=True, text=True).stdout.split()[0], head)
            self.assertEqual(ppf.publish(work, "plugins: x (plugin-pins-follow)", over=head), (head, False))
            with self.assertRaises(ValueError) as moved:  # a head this pass did not judge replaceable stays
                ppf.publish(work, "plugins: y (plugin-pins-follow)", fresh=True, over=OLD_HEAD)
            self.assertIn("stays", str(moved.exception))
            self.assertEqual(subprocess.run(["git", "ls-remote", "origin", f"refs/heads/{ppf.BRANCH}"], cwd=work,
                                            capture_output=True, text=True).stdout.split()[0], head)
            seen = []

            def stays():  # a rerun of the judged head's check passed while publish prepared the push
                last = "commit" if " commit " in log.read_text().splitlines()[-1] else log.read_text().splitlines()[-1]  # publish's last git command
                seen.append((subprocess.run(["git", "log", "-1", "--format=%s"], cwd=work, capture_output=True, text=True).stdout.strip(), last))
                return "a rerun of shard 1 of 5 passed"

            pushes = log.read_text().count("push")
            (work / ppf.PACKAGE).write_text((work / ppf.PACKAGE).read_text() + "\n")  # newer pins to commit
            with self.assertRaises(ppf.Kept):
                ppf.publish(work, "plugins: z (plugin-pins-follow)", fresh=True, over=head, stays=stays)
            self.assertEqual(seen, [("plugins: z (plugin-pins-follow)", "commit")])  # after the last git step before the push
            self.assertEqual(log.read_text().count("push"), pushes)
            self.assertEqual(subprocess.run(["git", "ls-remote", "origin", f"refs/heads/{ppf.BRANCH}"], cwd=work,
                                            capture_output=True, text=True).stdout.split()[0], head)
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
