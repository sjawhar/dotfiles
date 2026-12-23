"""pr-stale-rule parses GitHub's raw rulesets, branch and branch protection responses."""
import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'pr-stale-rule'
REPO = 'example/project'

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
calls = json.loads(open(os.environ['STALE_FIXTURE']).read())
endpoint = next(a for a in sys.argv[2:] if not a.startswith('-'))
if endpoint not in calls or calls[endpoint] is None:
    sys.exit(1)
sys.stdout.write(calls[endpoint])
'''


def rule(**parameters):
    return {'type': 'pull_request', 'ruleset_id': 1, 'parameters': {'required_approving_review_count': 1, **parameters}}


def both(dismiss=False, last_push=False):
    return rule(dismiss_stale_reviews_on_push=dismiss, require_last_push_approval=last_push)


def reviews(**fields):
    return {'url': 'x', 'required_status_checks': {}, 'required_pull_request_reviews': {'required_approving_review_count': 1, **fields}}


OFF = json.dumps({'name': 'main', 'protection': {'enabled': False}})
ON = json.dumps({'name': 'main', 'protection': {'enabled': True}})


def run(tmp_path: Path, rules, branch=OFF, protection=None, base='main'):
    enc = base.replace('/', '%2F')
    calls = {
        f'repos/{REPO}/rules/branches/{enc}': rules if rules is None or isinstance(rules, str) else json.dumps(rules),
        f'repos/{REPO}/branches/{enc}': branch,
        f'repos/{REPO}/branches/{enc}/protection': protection if protection is None or isinstance(protection, str) else json.dumps(protection),
    }
    (tmp_path / 'bin').mkdir(exist_ok=True)
    gh = tmp_path / 'bin' / 'gh'
    gh.write_text(FAKE_GH)
    gh.chmod(0o700)
    fixture = tmp_path / 'calls.json'
    fixture.write_text(json.dumps(calls))
    env = dict(os.environ, PATH=f'{tmp_path / "bin"}:{os.environ["PATH"]}', STALE_FIXTURE=str(fixture))
    done = subprocess.run(['bash', str(SCRIPT), REPO, base], env=env, text=True, capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
    verdict, reason = done.stdout.rstrip('\n').split('\t')
    return verdict, reason


@pytest.mark.parametrize('rules, branch, protection, want, why', [
    ([], OFF, None, 'no', 'no ruleset or classic protection'),
    ([both(), {'type': 'deletion'}], OFF, None, 'no', 'no ruleset or classic protection'),
    ([both(dismiss=True)], OFF, None, 'yes', 'a ruleset on main'),
    ([{}], OFF, None, 'unknown', 'not a list of rules'),
    ([{'type': 1}], OFF, None, 'unknown', 'not a list of rules'),
    (['pull_request'], OFF, None, 'unknown', 'not a list of rules'),
    ([both(last_push=True)], OFF, None, 'yes', 'a ruleset on main'),
    (json.dumps([both()]) + json.dumps([both(last_push=True)]), OFF, None, 'yes', 'a ruleset on main'),
    ([rule(dismiss_stale_reviews_on_push=False)], OFF, None, 'unknown', 'lacks'),
    ([rule(require_last_push_approval=False)], OFF, None, 'unknown', 'lacks'),
    ([{'type': 'pull_request'}], OFF, None, 'unknown', 'lacks'),
    ([rule(dismiss_stale_reviews_on_push='false', require_last_push_approval=False)], OFF, None, 'unknown', 'lacks'),
    (None, OFF, None, 'unknown', 'could not read the rulesets'),
    ('', OFF, None, 'unknown', 'not a list of rules'),
    ('{}', OFF, None, 'unknown', 'not a list of rules'),
    ([], None, None, 'unknown', 'could not read whether main has classic protection'),
    ([], json.dumps({'name': 'main', 'protection': None}), None, 'unknown', 'gives no protection.enabled'),
    ([], json.dumps({'name': 'main'}), None, 'unknown', 'gives no protection.enabled'),
    ([], ON, None, 'unknown', 'unreadable'),
    ([], ON, 'null', 'unknown', 'not an object'),
    ([], ON, reviews(dismiss_stale_reviews=True, require_last_push_approval=False), 'yes', 'classic protection on main'),
    ([], ON, reviews(dismiss_stale_reviews=False, require_last_push_approval=True), 'yes', 'classic protection on main'),
    ([], ON, reviews(dismiss_stale_reviews=False, require_last_push_approval=False), 'no', 'no ruleset or classic protection'),
    ([], ON, {'url': 'x', 'required_status_checks': {}}, 'no', 'no ruleset or classic protection'),
    ([], ON, {'url': 'x', 'required_pull_request_reviews': None}, 'unknown', 'lacks'),
    ([], ON, reviews(dismiss_stale_reviews=False), 'unknown', 'lacks'),
])
def test_reads_the_rule_from_raw_responses(tmp_path, rules, branch, protection, want, why):
    verdict, reason = run(tmp_path, rules, branch, protection)
    assert verdict == want, reason
    assert why in reason


def test_a_ruleset_that_sets_a_flag_decides_before_classic_protection_is_read(tmp_path):
    assert run(tmp_path, [both(dismiss=True)], branch=None)[0] == 'yes'


def test_a_base_with_a_slash_is_encoded(tmp_path):
    assert run(tmp_path, [both(last_push=True)], base='feat/x')[0] == 'yes'


def test_usage_error_exits_2():
    done = subprocess.run(['bash', str(SCRIPT), REPO], text=True, capture_output=True, timeout=30)
    assert done.returncode == 2
    assert done.stdout == ''
