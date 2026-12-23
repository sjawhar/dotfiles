"""plugins/sjawhar/scripts/pr-gates.sh counts gates by the base branch's rule on stale approvals.

A fake gh serves raw API JSON and runs the script's own --jq filter through jq; pr-gates.sh calls the real
scripts/pr-stale-rule, which reads the fake's raw rulesets and branch responses."""
import json
import os
from pathlib import Path
import subprocess

SCRIPT = Path(__file__).resolve().parents[2] / 'plugins' / 'sjawhar' / 'scripts' / 'pr-gates.sh'
REPO = 'example/project'
HEAD = 'abcdef1234567890abcdef1234567890abcdef12'
OLD = '1111aaaa2222bbbb3333cccc4444dddd5555eeee'

FAKE_GH = '''#!/usr/bin/env python3
import json, os, subprocess, sys
f = json.loads(open(os.environ['GATES_FIXTURE']).read())
args = sys.argv[1:]
if args[:2] == ['pr', 'view']:
    print(json.dumps(f['pr']))
    sys.exit(0)
endpoint = next(a for a in args[1:] if not a.startswith('-'))
doc = f['raw'].get(endpoint)
if doc is None:
    sys.exit(1)
text = doc if isinstance(doc, str) else json.dumps(doc)
if '--jq' in args:
    text = subprocess.run(['jq', '-rc', args[args.index('--jq') + 1]], input=text, text=True,
                          capture_output=True, check=True).stdout
sys.stdout.write(text)
'''


def run(tmp_path: Path, bodies, *, stale=False, decision=None):
    comments = [{'id': 100 + i, 'created_at': f'2026-01-01T00:00:{i:02}Z', 'body': body} for i, body in enumerate(bodies)]
    rule = {'type': 'pull_request', 'parameters': {'dismiss_stale_reviews_on_push': stale, 'require_last_push_approval': False}}
    fixture = {
        'pr': {'headRefOid': HEAD, 'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN', 'baseRefName': 'main',
               'reviewDecision': decision},
        'raw': {f'repos/{REPO}/issues/7/comments': comments,
                f'repos/{REPO}/rules/branches/main': [rule],
                f'repos/{REPO}/branches/main': {'name': 'main', 'protection': {'enabled': False}}},
    }
    (tmp_path / 'bin').mkdir(exist_ok=True)
    gh = tmp_path / 'bin' / 'gh'
    gh.write_text(FAKE_GH)
    gh.chmod(0o700)
    (tmp_path / 'fixture.json').write_text(json.dumps(fixture))
    env = dict(os.environ, PATH=f'{tmp_path / "bin"}:{os.environ["PATH"]}', GATES_FIXTURE=str(tmp_path / 'fixture.json'),
               REPO=REPO)
    done = subprocess.run(['bash', str(SCRIPT), '7'], env=env, text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    row = next(line for line in done.stdout.splitlines() if line.startswith('#7'))
    return row.split()


ROUND = [f'Verdict: MERGE at {OLD[:8]}', f'Verdict: APPROVE at {OLD[:8]}', f'Verdict: clean at {OLD[:8]}',
         f'Simplify record at {OLD[:8]}', f'Acceptance: PASS at {HEAD[:8]}']


def test_verdicts_and_simplify_at_an_older_head_count_where_the_base_keeps_approvals(tmp_path):
    row = run(tmp_path, ROUND)
    assert row[3:7] == ['3/3', 'yes', 'yes', 'no'], row
    assert row[7] == '-', row


def test_verdicts_and_simplify_at_an_older_head_do_not_count_where_the_base_makes_them_stale(tmp_path):
    row = run(tmp_path, ROUND, stale=True)
    assert row[3:7] == ['0/3', 'yes', 'NO', 'yes'], row
    assert 'reviews' in row and 'simplify' in row, row


def test_github_review_required_is_missing_where_the_base_makes_approvals_stale(tmp_path):
    at_head = [line.replace(OLD[:8], HEAD[:8]) for line in ROUND]
    assert run(tmp_path, at_head, stale=True)[7] == '-'
    assert 'github:REVIEW_REQUIRED' in run(tmp_path, at_head, stale=True, decision='REVIEW_REQUIRED')


def test_a_rejection_after_the_approvals_still_counts(tmp_path):
    row = run(tmp_path, ROUND + [f'Verdict: CHANGES at {OLD[:8]}'])
    assert row[3] == '0/3' and 'CHANGES(1)' in row, row


def test_acceptance_at_an_older_head_does_not_count(tmp_path):
    row = run(tmp_path, ROUND[:4] + [f'Acceptance: PASS at {OLD[:8]}'])
    assert row[4] == 'NO' and 'acceptance' in row, row


def test_a_line_that_says_simplify_did_not_run_is_no_record(tmp_path):
    row = run(tmp_path, ROUND[:3] + ['Simplify did not run: the PR changes prose only', ROUND[4]])
    assert row[5] == 'NO' and 'simplify' in row, row


def test_a_late_rejection_at_an_older_head_counts_where_the_base_makes_approvals_stale(tmp_path):
    at_head = [line.replace(OLD[:8], HEAD[:8]) for line in ROUND]
    row = run(tmp_path, at_head + [f'Verdict: CHANGES at {OLD[:8]}'], stale=True)
    assert row[3] == '0/3' and 'CHANGES(1)' in row, row


def test_a_line_that_says_the_simplify_record_is_missing_is_no_record(tmp_path):
    row = run(tmp_path, ROUND[:3] + ['Simplify record is missing for this PR', ROUND[4]])
    assert row[5] == 'NO' and 'simplify' in row, row
