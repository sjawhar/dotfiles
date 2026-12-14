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
    print(json.dumps(dict(b='VERDICT: APPROVE at ' + f['meta']['head'], t='2026-01-01T00:00:00Z', u='independent-reviewer', k='C')))
elif endpoint.endswith('/comments') and 'select((.user.login' in query:
    print('verdict artifact names the fixture head')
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

    def run_gate(self, *, head=None, count=3001, partial=None, merge_base=None, cwd=None, changes=None):
        head = head or self.head
        f = dict(meta=dict(head=head, base='main', baseSha=self.base_tip, files=count, state='open', draft=False,
                           add=3001, title='fixture'),
                 partial=self.partial if partial is None else partial, merge_base=merge_base or self.base,
                 changes=changes or {})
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
