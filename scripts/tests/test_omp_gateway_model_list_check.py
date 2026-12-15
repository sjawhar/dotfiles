#!/usr/bin/env python3
"""The gateway model check must restart with the warm endpoint-scoped roster.

Every test drives the real checker through a fake omp that stands in for omp's
endpoint- and HOME-scoped roster cache: online it writes one authoritative
`model_cache` row and returns a roster; behind a proxy it returns the cached
roster and records the row's `updated_at` so a test can see whether the checker
aged the cache before the restart.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHECK = Path(os.environ.get('CHECKER_PATH', str(Path(__file__).resolve().parents[2] / 'scripts' / 'omp-gateway-model-list-check')))

SYSTEMD = '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
i = args.index('env')
os.execvp('env', args[i:])
'''

# provider_id namespace and authoritative flag are read from the environment so a
# test can plant a row the checker's guard must reject (wrong namespace, or not
# authoritative). Online the fake lists CACHE_ROSTER; behind a proxy it returns the
# cached roster and records the stored updated_at it read.
FAKE_OMP = '''#!/usr/bin/env python3
import json, os, pathlib, sqlite3, time
agent = pathlib.Path(os.environ['PI_CODING_AGENT_DIR'])
proxy = os.environ.get('HTTPS_PROXY', '')
roster = json.loads(os.environ.get('CACHE_ROSTER', '["served-model"]'))
online_roster = json.loads(os.environ.get('ONLINE_ROSTER', json.dumps(roster)))
ns = os.environ.get('CACHE_NS', 'openai:endpoint-v2:test')
auth = int(os.environ.get('CACHE_AUTH', '1'))
db = sqlite3.connect(agent / 'models.db')
db.execute('create table if not exists model_cache (provider_id text, authoritative integer, updated_at integer, models text)')
seen = None
if proxy:
    row = db.execute("select updated_at from model_cache where provider_id like 'openai:%endpoint-v2:%' and authoritative = 1").fetchone()
    seen = row[0] if row else None
    out = roster
else:
    out = online_roster
    if not os.environ.get('NO_CACHE'):
        db.execute('delete from model_cache')
        db.execute('insert into model_cache values (?, ?, ?, ?)', (ns, auth, int(time.time() * 1000), json.dumps([{'id': m} for m in roster])))
        db.commit()
db.close()
with open(os.environ['TRACE'], 'a') as f:
    f.write(json.dumps({'agent': str(agent), 'proxy': proxy, 'roster': out, 'seen_updated_at': seen}) + '\\n')
print(json.dumps([{'id': m} for m in out]))
'''


class Gateway(BaseHTTPRequestHandler):
    SERVED = ['served-model']

    def do_GET(self):
        if self.path == '/v1/models':
            value = {'data': [{'id': m, 'object': 'model', 'owned_by': 'openai'} for m in self.SERVED]}
        elif self.path == '/v1/model/info':
            value = {'data': [{'model_name': m, 'litellm_params': {'model': f'openai/{m}'}} for m in self.SERVED]}
        else:
            self.send_error(404)
            return
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002 - matches BaseHTTPRequestHandler
        pass


def prepare(tmp_path, served=('served-model',)):
    home = tmp_path / 'outer'
    shims = home / '.dotfiles' / 'shims'
    shims.mkdir(parents=True)
    systemd = shims / 'systemd-run'
    systemd.write_text(SYSTEMD)
    systemd.chmod(0o755)
    omp = tmp_path / 'omp'
    omp.write_text(FAKE_OMP)
    omp.chmod(0o755)
    handler = type('G', (Gateway,), {'SERVED': list(served)})
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gateway = f'http://127.0.0.1:{server.server_port}'
    models = tmp_path / 'models.yml'
    models.write_text(f'providers:\n  openai:\n    baseUrl: {gateway}/v1\n    apiKey: token\n')
    trace = tmp_path / 'trace'
    env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp_path))
    return server, gateway, models, omp, trace, env


def run_check(models, omp, gateway, env, trace, *extra, fake=None):
    # The checker runs the fake under `env -i`, so the fake's variables (TRACE and its
    # CACHE_* controls) must travel as the checker's own `--env` flags, not in this process.
    passed = {'TRACE': str(trace), **(fake or {})}
    env_flags = [flag for key, value in passed.items() for flag in ('--env', f'{key}={value}')]
    return subprocess.run([sys.executable, str(CHECK), '--provider', 'openai', '--omp', str(omp),
                           '--models', str(models), '--gateway', gateway, '--no-token', '--json',
                           *env_flags, *extra], capture_output=True, text=True, env=env)


def test_restart_reuses_the_warm_home_and_ages_the_cache_before_blocking_discovery(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery')
    finally:
        server.shutdown()
    assert run.returncode == 0, (run.stdout, run.stderr)
    report = json.loads(run.stdout)
    assert report['listed'] == ['served-model'] and report['warm_listed'] == ['served-model']
    assert report['warm_not_restarted'] == [] and report['restarted_not_warm'] == []
    assert report['listed_not_served'] == [] and report['served_not_listed'] == []
    warm, offline = [json.loads(line) for line in trace.read_text().splitlines()]
    # Same HOME and agent dir across the two runs.
    assert warm['agent'] == offline['agent']
    assert not warm['proxy'] and offline['proxy'].startswith('http://127.0.0.1:')
    # The restart saw a cache aged past omp's 30-minute TTL, so it would attempt a refresh.
    assert offline['seen_updated_at'] is not None
    assert offline['seen_updated_at'] < int(time.time() * 1000) - 30 * 60 * 1000


def test_restart_that_drops_a_warm_row_fails_even_when_listed_equals_served(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    # Online lists two ids; the cached/restart roster drops one. The gateway serves only the kept
    # one, so listed == served on the restart leg even though the cached roster was lost.
    fake = {'ONLINE_ROSTER': json.dumps(['served-model', 'extra-model']),
            'CACHE_ROSTER': json.dumps(['served-model'])}
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery', fake=fake)
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert report['warm_listed'] == ['extra-model', 'served-model']
    assert report['listed'] == ['served-model']
    assert report['listed_not_served'] == [] and report['served_not_listed'] == []
    assert report['warm_not_restarted'] == ['extra-model']
    assert run.returncode == 1 and report['verdict'] == 'FAIL'


def test_restart_without_authoritative_cache_is_unknown(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery', fake={'NO_CACHE': '1'})
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'cache' in report['unknown'].lower()


def test_restart_with_a_wrong_namespace_cache_row_is_unknown(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    # An authoritative row for some other endpoint must not satisfy this provider's guard.
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery',
                        fake={'CACHE_NS': 'openai:models-v1:other'})
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'no authoritative endpoint roster cache' in report['unknown'].lower()


def test_restart_with_a_non_authoritative_cache_row_is_unknown(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    # A non-authoritative roster is not one the endpoint committed to; it must not pass.
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery', fake={'CACHE_AUTH': '0'})
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'no authoritative endpoint roster cache' in report['unknown'].lower()


def test_unreadable_models_file_is_unknown_not_a_traceback(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = run_check(tmp_path / 'does-not-exist.yml', omp, gateway, env, trace)
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'cannot read' in report['unknown'] and 'Traceback' not in run.stderr


def test_override_agent_directory_is_rejected_before_touching_external_cache(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    external = tmp_path / 'external-agent'
    external.mkdir()
    (external / 'models.yml').write_text(models.read_text())
    try:
        run = run_check(models, omp, gateway, env, trace, '--no-discovery',
                        fake={'PI_CODING_AGENT_DIR': str(external)})
    finally:
        server.shutdown()
    assert run.returncode == 2
    assert json.loads(run.stdout)['verdict'] == 'UNKNOWN'
    assert not (external / 'models.db').exists()
