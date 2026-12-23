"""Exercise pr-gate with real Git objects and fixture GitHub responses."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

GATE = Path(__file__).resolve().parents[1] / "pr-gate"
REPO = 'example/project'


class GateFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.repo = cls.root / 'tree'
        cls.repo.mkdir()
        cls.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        cls.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        cls.git('init', '-q', '--template=')
        cls.git('remote', 'add', 'origin', f'https://github.com/{REPO}.git')
        cls.git('config', 'user.name', 'Fixture')
        cls.git('config', 'user.email', 'fixture@example.test')
        (cls.repo / 'previous').write_text('rename me\n')
        (cls.repo / 'stable').write_text('same\n')
        (cls.repo / 'handoff-source').write_text('file to move into the handoff directory\n')
        (cls.repo / '.legion').mkdir()
        (cls.repo / '.legion' / 'old-handoff').write_text('file to move out of the handoff directory\n')
        cls.git('add', '.')
        cls.git('commit', '-qm', 'base')
        cls.base = cls.git('rev-parse', 'HEAD')
        (cls.repo / 'stable').write_text('base-only change\n')
        cls.git('commit', '-qam', 'base advances independently')
        cls.base_tip = cls.git('rev-parse', 'HEAD')
        cls.git('checkout', '-q', '--detach', cls.base)
        cls.git('mv', 'previous', 'current')
        cls.partial = [dict(filename='current', status='renamed', previous_filename='previous')]
        for i in range(2999):
            name = f'file-{i:04}'
            (cls.repo / name).write_text(f'{i}\n')
            cls.partial.append(dict(filename=name, status='added'))
        (cls.repo / 'last').write_text('end\n')
        cls.git('add', '.')
        cls.git('commit', '-qm', 'large change')
        cls.head = cls.git('rev-parse', 'HEAD')
        cls.git('mv', 'handoff-source', '.legion/handoff.json')
        cls.git('commit', '-qm', 'handoff outside the returned page')
        cls.held = cls.git('rev-parse', 'HEAD')
        cls.git('checkout', '-q', '--detach', cls.head)
        cls.git('mv', '.legion/old-handoff', 'former-handoff')
        cls.git('commit', '-qm', 'rename out of the handoff directory')
        cls.released = cls.git('rev-parse', 'HEAD')
        cls.bin = cls.root / 'bin'
        cls.bin.mkdir()
        gh = cls.bin / 'gh'
        gh.write_text('''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
f = json.loads(Path(os.environ['GATE_FIXTURE_PATH']).read_text())
args = sys.argv[2:]
endpoint = next(a for a in args if not a.startswith('-'))
if endpoint in f['raw']:
    # A raw API response; None is a failed call. --jq runs the caller's own filter, as gh does: strings raw, JSON compact.
    doc = f['raw'][endpoint]
    if doc is None:
        sys.exit(1)
    text = doc if isinstance(doc, str) else json.dumps(doc)
    if '--jq' in args:
        text = subprocess.run(['jq', '-rc', args[args.index('--jq') + 1]], input=text, text=True,
                              capture_output=True, check=True).stdout
    sys.stdout.write(text)
elif endpoint.endswith('/pulls/1'):
    counter = Path(os.environ['GATE_FIXTURE_PATH']).with_suffix('.reads')
    reads = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(reads))
    print(json.dumps(f['meta'] | f['changes'].get(str(reads), {})))
elif '/files?' in endpoint:
    for row in f['partial']:
        print(json.dumps(dict(previous_filename=None) | row))
elif endpoint == f"repos/example/project/compare/{f['meta']['baseSha']}...{f['meta']['head']}?per_page=1":
    print(f['merge_base'])
elif 'check-runs' in endpoint:
    print(json.dumps(dict(t=1, name='CI', status='completed', conclusion='success', started_at='2026-01-01')))
elif endpoint.endswith(('/commits', '/status')):
    pass
else:
    print('unexpected fixture call: ' + endpoint, file=sys.stderr)
    sys.exit(1)
''')
        gh.chmod(0o700)

    @classmethod
    def git(cls, *args):
        return subprocess.check_output(['git', *args], cwd=cls.repo, env=cls.env, text=True).strip()

    def run_gate(self, *, head=None, count=3001, partial=None, merge_base=None, cwd=None, changes=None, raw=None):
        head = head or self.head
        prefix = 'repos/example/project'
        f = dict(meta=dict(head=head, base='main', baseSha=self.base_tip, files=count, state='open', draft=False,
                           add=3001, title='fixture'),
                 partial=self.partial if partial is None else partial, merge_base=merge_base or self.base,
                 changes=changes or {},
                 raw={f'{prefix}/issues/1/comments': [comment(f'VERDICT: APPROVE at {head}')],
                      f'{prefix}/pulls/1/reviews': [],
                      'graphql': graphql(None),
                      f'{prefix}/rules/branches/main': [ruleset()],
                      f'{prefix}/branches/main': {'name': 'main', 'protection': {'enabled': False}},
                      f'{prefix}/branches/main/protection': None} | {f'{prefix}/{k}' if k != 'graphql' else k: v
                                                                       for k, v in (raw or {}).items()})
        f['meta']['del'] = 0
        env = dict(self.env, PATH=f'{self.bin}:{self.env["PATH"]}')
        payload = self.root / 'fixture.json'
        payload.with_suffix('.reads').unlink(missing_ok=True)
        payload.write_text(json.dumps(f))
        env['GATE_FIXTURE_PATH'] = str(payload)
        result = subprocess.run(['bash', str(GATE), REPO, '1', head], cwd=cwd or self.repo, env=env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45)
        return result.returncode, result.stdout

    def test_complete_pinned_diff_recovers_the_cap(self):
        rc, out = self.run_gate()
        self.assertEqual(rc, 0, out)
        self.assertIn('GATE READS GREEN', out)

    def test_handoff_missing_from_api_still_blocks(self):
        rc, out = self.run_gate(head=self.held, count=3002)
        self.assertEqual(rc, 1, out)
        self.assertIn('.legion/handoff.json', out)
        self.assertNotIn('SHORT READ', out)

    def test_rename_out_of_handoff_directory_is_not_a_remaining_handoff(self):
        rc, out = self.run_gate(head=self.released, count=3002)
        self.assertEqual(rc, 0, out)
        self.assertIn('checked 3002 paths', out)

    def test_out_of_range_changed_file_count_fails_closed(self):
        rc, out = self.run_gate(count=2**63, partial=self.partial[:1])
        self.assertEqual(rc, 1, out)
        self.assertIn('could not verify PR commits and changed file count', out)

    def test_missing_checkout_fails_closed(self):
        rc, out = self.run_gate(cwd=self.root)
        self.assertEqual(rc, 1, out)
        self.assertIn('SHORT READ', out)

    def test_reported_count_disagreement_fails_closed(self):
        rc, out = self.run_gate(count=3002)
        self.assertEqual(rc, 1, out)
        self.assertIn('SHORT READ', out)

    def test_returned_rename_disagreement_fails_closed(self):
        partial = [dict(self.partial[0], previous_filename='other'), *self.partial[1:]]
        rc, out = self.run_gate(partial=partial)
        self.assertEqual(rc, 1, out)
        self.assertIn('SHORT READ', out)

    def test_merge_base_disagreement_fails_closed(self):
        rc, out = self.run_gate(merge_base=self.head)
        self.assertEqual(rc, 1, out)
        self.assertIn('SHORT READ', out)

    def test_invalid_changed_file_count_fails_closed(self):
        rc, out = self.run_gate(count=None, partial=self.partial[:1])
        self.assertNotIn('GATE READS GREEN', out)
        self.assertNotEqual(rc, 0, out)

    def test_overcount_fails_closed(self):
        rc, out = self.run_gate(count=1, partial=self.partial[:2])
        self.assertEqual(rc, 1, out)
        self.assertIn('file count', out)

    def test_duplicate_and_bad_rename_in_complete_list_fail_closed(self):
        for partial in ([self.partial[0]] * 2, [dict(filename='current', status='renamed')]):
            with self.subTest(partial=partial):
                rc, out = self.run_gate(count=len(partial), partial=partial)
                self.assertEqual(rc, 1, out)
                self.assertIn('file list', out)

    def test_metadata_change_refuses_capped_file_list(self):
        rc, out = self.run_gate(changes={'2': {'baseSha': self.held}})
        self.assertEqual(rc, 1, out)
        self.assertIn('PR changed during', out)

    def test_metadata_change_refuses_final_verdict(self):
        rc, out = self.run_gate(changes={'3': {'head': self.held}})
        self.assertEqual(rc, 1, out)
        self.assertIn('PR changed during', out)

    def run_verdicts(self, *, comments=(), reviews=(), decision=None, rules=None, branch=None, protection=None):
        raw = {'issues/1/comments': list(comments), 'pulls/1/reviews': list(reviews), 'graphql': graphql(decision)}
        if rules is not None:
            raw['rules/branches/main'] = rules
        if branch is not None:
            raw['branches/main'] = branch
        if protection is not None:
            raw['branches/main/protection'] = protection
        return self.run_gate(raw=raw)

    def test_approval_at_an_older_head_counts_where_the_base_keeps_approvals(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.held}')])
        self.assertEqual(rc, 0, out)
        self.assertIn('stale=no', out)
        self.assertIn(f'newest verdict names {self.held[:8]}, not {self.head[:8]}: it still counts', out)

    def test_submitted_approval_at_an_older_commit_counts_where_the_base_keeps_approvals(self):
        rc, out = self.run_verdicts(reviews=[review('APPROVED', '', self.held)])
        self.assertEqual(rc, 0, out)

    def test_readable_classic_protection_that_keeps_approvals_counts_an_older_approval(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.held}')], rules=[],
                                    branch={'protection': {'enabled': True}}, protection=classic(False, False))
        self.assertEqual(rc, 0, out)
        self.assertIn('stale=no', out)

    def test_dismissed_review_whose_body_approves_is_no_approval(self):
        rc, out = self.run_verdicts(reviews=[review('DISMISSED', f'VERDICT: APPROVE at {self.held}', self.held)])
        self.assertEqual(rc, 1, out)
        self.assertIn('no positive verdict in the explicit form', out)

    def test_prose_asking_for_approval_is_no_approval(self):
        rc, out = self.run_verdicts(comments=[comment('Reviewer: please APPROVE once CI settles. LGTM from me.')])
        self.assertEqual(rc, 1, out)
        self.assertIn('no positive verdict in the explicit form', out)

    def test_prose_asking_for_approval_does_not_supersede_a_rejection(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: REQUEST_CHANGES at {self.held}', t=1),
                                              comment('Fixed both findings; please APPROVE', t=2)])
        self.assertEqual(rc, 1, out)
        self.assertIn('LATEST verdict is a CHANGE REQUEST', out)

    def test_rejection_at_an_older_head_still_blocks_where_the_base_keeps_approvals(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: REQUEST_CHANGES at {self.held}')])
        self.assertEqual(rc, 1, out)
        self.assertIn('stale=no', out)
        self.assertIn('LATEST verdict is a CHANGE REQUEST', out)

    def test_requested_changes_review_blocks_whatever_its_body_recounts(self):
        rc, out = self.run_verdicts(reviews=[review('CHANGES_REQUESTED', f'Approved at {self.held} in round 1.', self.held)])
        self.assertEqual(rc, 1, out)
        self.assertIn('LATEST verdict is a CHANGE REQUEST', out)

    def test_where_the_base_makes_approvals_stale_an_older_verdict_does_not_count(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.held}')],
                                    rules=[ruleset(dismiss=True)])
        self.assertEqual(rc, 1, out)
        self.assertIn('stale=yes (a ruleset on main', out)
        self.assertIn(f'no positive verdict names {self.head[:8]}', out)

    def test_where_the_base_makes_approvals_stale_a_verdict_at_the_head_counts(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.head}')],
                                    rules=[ruleset(last_push=True)])
        self.assertEqual(rc, 0, out)
        self.assertIn(f'a positive verdict names {self.head[:8]}', out)

    def test_where_the_base_makes_approvals_stale_github_review_required_blocks(self):
        rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.head}')],
                                    rules=[ruleset(dismiss=True)], decision='REVIEW_REQUIRED')
        self.assertEqual(rc, 1, out)
        self.assertIn('GitHub reviewDecision=REVIEW_REQUIRED', out)

    def test_where_the_base_makes_approvals_stale_github_approval_counts(self):
        rc, out = self.run_verdicts(reviews=[review('APPROVED', '', self.held)], rules=[ruleset(dismiss=True)],
                                    decision='APPROVED')
        self.assertEqual(rc, 0, out)
        self.assertIn('GitHub reviewDecision=APPROVED', out)

    def test_unreadable_rules_check_as_stale_and_say_which_read_failed(self):
        for kwargs, why in ((dict(rules='{}'), 'not a list of rules'),
                            (dict(rules=[{'type': 'pull_request', 'parameters': {'dismiss_stale_reviews_on_push': False}}]),
                             'lacks'),
                            (dict(rules=[], branch={'protection': None}), 'gives no protection.enabled'),
                            (dict(rules=[], branch={'protection': {'enabled': True}}), 'review settings are unreadable')):
            with self.subTest(why=why):
                rc, out = self.run_verdicts(comments=[comment(f'VERDICT: APPROVE at {self.held}')], **kwargs)
                self.assertEqual(rc, 1, out)
                self.assertIn('stale=unknown (', out)
                self.assertIn(why, out)
                self.assertIn(f'no positive verdict names {self.head[:8]}', out)


def comment(body, t=0):
    return {'id': 100 + t, 'created_at': f'2026-01-01T00:00:0{t}Z', 'user': {'login': 'independent-reviewer'}, 'body': body}


def review(state, body, commit_id, t=0):
    return {'id': 200 + t, 'state': state, 'body': body, 'commit_id': commit_id,
            'submitted_at': f'2026-01-01T00:00:0{t}Z', 'user': {'login': 'independent-reviewer'}}


def graphql(decision):
    return {'data': {'repository': {'pullRequest': {'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN',
                                                    'reviewDecision': decision, 'reviewThreads': {'nodes': []}}}}}


def ruleset(dismiss=False, last_push=False):
    return {'type': 'pull_request', 'parameters': {'dismiss_stale_reviews_on_push': dismiss,
                                                   'require_last_push_approval': last_push}}


def classic(dismiss, last_push):
    return {'required_pull_request_reviews': {'dismiss_stale_reviews': dismiss, 'require_last_push_approval': last_push}}
