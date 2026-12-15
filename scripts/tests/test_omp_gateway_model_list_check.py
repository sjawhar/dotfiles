#!/usr/bin/env python3
"""The gateway model check must restart with the warm endpoint-scoped roster."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHECK = Path(os.environ.get('CHECKER_PATH', str(Path(__file__).resolve().parents[2] / 'scripts' / 'omp-gateway-model-list-check')))

SYSTEMD = '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
i = args.index('env')
os.execvp('env', args[i:])
'''
# The external executable stands in for omp's endpoint- and HOME-scoped cache.
# It deliberately offers a DIFFERENT roster on a cold offline start.
FAKE_OMP = '''#!/usr/bin/env python3
import json, os, pathlib, sqlite3, sys
home = pathlib.Path(os.environ['HOME'])
agent = pathlib.Path(os.environ['PI_CODING_AGENT_DIR'])
config = (agent / 'models.yml').read_text()
base = next(line.strip().split('baseUrl:', 1)[1].strip() for line in config.splitlines() if line.strip().startswith('baseUrl:'))
proxy = os.environ.get('HTTPS_PROXY', '')
cache = agent / 'fake-models.json'
try: saved = json.loads(cache.read_text())
except FileNotFoundError: saved = {}
if proxy:
    roster = saved.get(base, ['cold-catalog-row'])
else:
    roster = ['served-model']
    saved[base] = roster
    cache.write_text(json.dumps(saved))
    if not os.environ.get('NO_CACHE'):
        with sqlite3.connect(agent / 'models.db') as db:
            db.execute('create table if not exists model_cache (provider_id text, authoritative integer, models text)')
            db.execute('delete from model_cache')
            db.execute('insert into model_cache values (?, 1, ?)', ('openai:endpoint-v2:test', json.dumps(roster)))
with open(os.environ['TRACE'], 'a') as f:
    f.write(json.dumps({'home':str(home), 'agent':str(agent), 'base':base, 'proxy':proxy, 'roster':roster}) + '\\n')
print(json.dumps([{'id': model} for model in roster]))
'''

class Gateway(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/v1/models':
            value = {'data': [{'id':'served-model', 'object':'model', 'owned_by':'openai'}]}
        elif self.path == '/v1/model/info':
            value = {'data': [{'model_name':'served-model', 'litellm_params':{'model':'openai/served-model'}}]}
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


def prepare(tmp_path):
    home = tmp_path / 'outer'
    shims = home / '.dotfiles' / 'shims'
    shims.mkdir(parents=True)
    systemd = shims / 'systemd-run'
    systemd.write_text(SYSTEMD)
    systemd.chmod(0o755)
    omp = tmp_path / 'omp'
    omp.write_text(FAKE_OMP)
    omp.chmod(0o755)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    gateway = f'http://127.0.0.1:{server.server_port}'
    models = tmp_path / 'models.yml'
    models.write_text(f'providers:\n  openai:\n    baseUrl: {gateway}/v1\n    apiKey: token\n')
    trace = tmp_path / 'trace'
    env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp_path))
    return server, gateway, models, omp, trace, env


def test_restart_keeps_warm_home_and_endpoint_while_blocking_list(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = subprocess.run([sys.executable, str(CHECK), '--provider', 'openai', '--omp', str(omp),
                              '--models', str(models), '--gateway', gateway, '--no-token', '--json',
                              '--no-discovery', '--env', f'TRACE={trace}'], capture_output=True, text=True, env=env)
    finally:
        server.shutdown()
    assert run.returncode == 0, (run.stdout, run.stderr)
    report = json.loads(run.stdout)
    assert report['listed'] == ['served-model']
    assert report['listed_not_served'] == [] and report['served_not_listed'] == []
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(events) == 2
    warm, offline = events
    assert warm['home'] == offline['home'] and warm['agent'] == offline['agent']
    assert warm['base'] == offline['base'] == gateway + '/v1'
    assert not warm['proxy'] and offline['proxy'].startswith('http://127.0.0.1:')
    assert offline['roster'] == ['served-model']


def test_offline_start_without_warm_cache_does_not_fake_a_cached_roster(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        agent = tmp_path / 'cold' / '.omp' / 'agent'
        agent.mkdir(parents=True)
        (agent / 'models.yml').write_text(models.read_text())
        result = subprocess.run([str(omp)], text=True, capture_output=True,
            env=dict(env, HOME=str(tmp_path / 'cold'), PI_CODING_AGENT_DIR=str(agent),
                     TRACE=str(trace), HTTPS_PROXY='http://127.0.0.1:9'))
    finally:
        server.shutdown()
    assert result.returncode == 0
    assert json.loads(result.stdout) == [{'id': 'cold-catalog-row'}]


def test_restart_without_authoritative_cache_is_unknown(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = subprocess.run([sys.executable, str(CHECK), '--provider', 'openai', '--omp', str(omp),
                              '--models', str(models), '--gateway', gateway, '--no-token', '--json',
                              '--no-discovery', '--env', f'TRACE={trace}', '--env', 'NO_CACHE=1'],
                             capture_output=True, text=True, env=env)
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'cache' in report['unknown'].lower()


# Online the endpoint lists two ids; the restart drops one. The gateway serves only the
# kept one, so listed == served on the restart leg even though the cached roster was lost.
DROPPING_OMP = '''#!/usr/bin/env python3
import json, os, pathlib, sqlite3
agent = pathlib.Path(os.environ['PI_CODING_AGENT_DIR'])
proxy = os.environ.get('HTTPS_PROXY', '')
roster = ['served-model'] if proxy else ['served-model', 'extra-model']
if not proxy:
    with sqlite3.connect(agent / 'models.db') as db:
        db.execute('create table if not exists model_cache (provider_id text, authoritative integer, models text)')
        db.execute('delete from model_cache')
        db.execute('insert into model_cache values (?, 1, ?)', ('openai:endpoint-v2:test', json.dumps([{'id': m} for m in roster])))
print(json.dumps([{'id': m} for m in roster]))
'''


def test_restart_that_drops_a_warm_row_fails_even_when_listed_equals_served(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    omp.write_text(DROPPING_OMP)
    omp.chmod(0o755)
    try:
        run = subprocess.run([sys.executable, str(CHECK), '--provider', 'openai', '--omp', str(omp),
                              '--models', str(models), '--gateway', gateway, '--no-token', '--json',
                              '--no-discovery'], capture_output=True, text=True, env=env)
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert report['warm_listed'] == ['extra-model', 'served-model']
    assert report['listed'] == ['served-model']
    assert report['listed_not_served'] == [] and report['served_not_listed'] == []
    assert report['warm_not_restarted'] == ['extra-model']
    assert run.returncode == 1 and report['verdict'] == 'FAIL'


def test_unreadable_models_file_is_unknown_not_a_traceback(tmp_path):
    server, gateway, models, omp, trace, env = prepare(tmp_path)
    try:
        run = subprocess.run([sys.executable, str(CHECK), '--provider', 'openai', '--omp', str(omp),
                              '--models', str(tmp_path / 'does-not-exist.yml'), '--gateway', gateway,
                              '--no-token', '--json'], capture_output=True, text=True, env=env)
    finally:
        server.shutdown()
    report = json.loads(run.stdout)
    assert run.returncode == 2 and report['verdict'] == 'UNKNOWN'
    assert 'cannot read' in report['unknown'] and 'Traceback' not in run.stderr
