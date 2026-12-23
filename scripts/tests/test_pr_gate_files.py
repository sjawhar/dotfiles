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
import json, os, sys
from pathlib import Path
f = json.loads(Path(os.environ['GATE_FIXTURE_PATH']).read_text())
endpoint = sys.argv[2]
query = sys.argv[-1]
if endpoint.endswith('/pulls/1'):
    counter = Path(os.environ['GATE_FIXTURE_PATH']).with_suffix('.reads')
    reads = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(reads))
    print(json.dumps(f['meta'] | f['changes'].get(str(reads), {})))
elif '/files?' in endpoint:
    for row in f['partial']:
        print(json.dumps(dict(previous_filename=None) | row))
elif endpoint == f"repos/example/project/compare/{f['meta']['baseSha']}...{f['meta']['head']}?per_page=1":
    print(f['merge_base'])
elif endpoint == 'graphql':
    print(json.dumps({'data': {'repository': {'pullRequest': {'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN', 'reviewThreads': {'nodes': []}}}}}))
elif 'check-runs' in endpoint:
    print(json.dumps(dict(t=1, name='CI', status='completed', conclusion='success', started_at='2026-01-01')))
elif endpoint.endswith('/comments') and 'select((.user.login' in query and '|{t:' in query:
    print(json.dumps(dict(b=f['verdict'], t='2026-01-01T00:00:00Z', u='independent-reviewer', k='C')))
elif endpoint.endswith('/comments') and 'select((.user.login' in query:
    if f['meta']['head'][:7] in f['verdict']:
        print('verdict artifact names the fixture head')
elif '/rules/branches/' in endpoint:
    if f['rules']['ruleset'] is None:
        sys.exit(1)
    for value in f['rules']['ruleset']:
        print(value)
elif endpoint.endswith('/protection'):
    if f['rules']['classic_detail'] is None:
        sys.exit(1)
    print(f['rules']['classic_detail'])
elif endpoint == 'repos/example/project/branches/main':
    if f['rules']['classic'] is None:
        sys.exit(1)
    print(f['rules']['classic'])
elif endpoint.startswith('repos/example/project/compare/main...'):
    rows = f['compare'].get(endpoint.rsplit('...', 1)[1])
    if rows is None:
        sys.exit(1)
    print('\\n'.join(rows))
elif endpoint.endswith(('/commits', '/reviews', '/comments', '/status')):
    pass
else:
    print('unexpected fixture call: ' + endpoint, file=sys.stderr)
    sys.exit(1)
''')
        gh.chmod(0o700)

    @classmethod
    def git(cls, *args):
        return subprocess.check_output(['git', *args], cwd=cls.repo, env=cls.env, text=True).strip()

    def run_gate(self, *, head=None, count=3001, partial=None, merge_base=None, cwd=None, changes=None, verdict=None,
                 rules=None, compare=None):
        head = head or self.head
        f = dict(meta=dict(head=head, base='main', baseSha=self.base_tip, files=count, state='open', draft=False,
                           add=3001, title='fixture'),
                 partial=self.partial if partial is None else partial, merge_base=merge_base or self.base,
                 changes=changes or {}, verdict=verdict or f'VERDICT: APPROVE at {head}',
                 rules=dict(dict(ruleset=['false'], classic='false', classic_detail=None), **(rules or {})),
                 compare=compare or {})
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

    def own_diff(self, *, changed):
        rows = [f'{row["filename"]}\t1\t0\t"+x"' for row in self.partial] + ['last\t1\t0\t"+end"']
        if changed:
            rows[-1] = 'last\t1\t0\t"+changed"'
        return rows

    def run_older_verdict(self, verdict_word='APPROVE', *, changed=True, **rules):
        return self.run_gate(verdict=f'VERDICT: {verdict_word} at {self.held}', rules=rules,
                             compare={self.held: self.own_diff(changed=changed), self.head: self.own_diff(changed=False)})

    def test_approval_at_an_older_head_counts_where_the_base_keeps_approvals(self):
        rc, out = self.run_older_verdict()
        self.assertEqual(rc, 0, out)
        self.assertIn('stale=no', out)
        self.assertIn(f'newest verdict names {self.held[:8]}, not {self.head[:8]}: it still counts', out)
        self.assertNotIn('PR-own diff', out)

    def test_readable_classic_protection_that_keeps_approvals_counts_an_older_approval(self):
        rc, out = self.run_older_verdict(ruleset=[], classic='true', classic_detail='false')
        self.assertEqual(rc, 0, out)
        self.assertIn('stale=no', out)

    def test_rejection_at_an_older_head_still_blocks_where_the_base_keeps_approvals(self):
        rc, out = self.run_older_verdict('REQUEST_CHANGES')
        self.assertEqual(rc, 1, out)
        self.assertIn('stale=no', out)
        self.assertIn('LATEST verdict is a CHANGE REQUEST', out)

    def test_ruleset_that_dismisses_stale_reviews_needs_a_verdict_that_covers_the_head(self):
        rc, out = self.run_older_verdict(ruleset=['false', 'true'])
        self.assertEqual(rc, 1, out)
        self.assertIn('stale=yes (a ruleset on main', out)
        self.assertIn('PR-own diff CHANGED', out)
        self.assertIn('no verdict artifact names', out)

    def test_ruleset_that_dismisses_stale_reviews_carries_an_identical_diff(self):
        rc, out = self.run_older_verdict(changed=False, ruleset=['true'])
        self.assertEqual(rc, 0, out)
        self.assertIn('stale=yes', out)
        self.assertIn('PR-own diff IDENTICAL', out)

    def test_classic_protection_that_dismisses_stale_reviews_needs_a_verdict_that_covers_the_head(self):
        rc, out = self.run_older_verdict(ruleset=[], classic='true', classic_detail='true')
        self.assertEqual(rc, 1, out)
        self.assertIn('stale=yes (classic protection on main', out)
        self.assertIn('no verdict artifact names', out)

    def test_unreadable_rules_check_as_stale_and_say_which_read_failed(self):
        for rules, why in ((dict(ruleset=None), 'could not read the rulesets on main'),
                           (dict(ruleset=[], classic=None), 'could not read whether main has classic protection'),
                           (dict(ruleset=[], classic='true', classic_detail=None), 'review settings are unreadable')):
            with self.subTest(rules=rules):
                rc, out = self.run_older_verdict(**rules)
                self.assertEqual(rc, 1, out)
                self.assertIn('stale=unknown (', out)
                self.assertIn(why, out)
                self.assertIn('no verdict artifact names', out)
