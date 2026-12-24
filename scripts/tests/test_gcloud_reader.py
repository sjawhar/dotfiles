#!/usr/bin/env python3
"""scripts/gcloud-reader: one Google read as an agent reader account, through the broker.

gcloud-reader asks the agent-secrets client for METADATA_READ (a token of
metadata-reader@theorem-agent-infra), under --as legion LEGION_READ (a token of
legion-reader@theorem-agent-infra) or under --as root-state ROOT_STATE_READ (a token of
root-state-reader@theorem-agent-root), always with the caller's GCLOUD_READER_REASON as --reason and
with --ttl 1h: the broker refuses a request with no lifetime on a secret whose
max-grant is an hour. The broker releases a google-service-account secret as a bare access token
(cybermonklabs/legion packages/envoy/internal/broker/secrets/googleserviceaccount.go, Minted{Value:
token.AccessToken}), which the fake client below hands over the same way. The token goes to
0600 files of a directory removed on exit, never into an argument list, and the command runs with
CLOUDSDK_AUTH_ACCESS_TOKEN_FILE set to it, BIGQUERYRC naming a bigqueryrc that gives bq the token,
core/check_gce_metadata off, a fresh CLOUDSDK_CONFIG and gcloud's file logging off. The real-bq
cases run the SDK's bq against stand-ins for the metadata server and the BigQuery API.

Under --as legion, --id-token AUDIENCE and --aws-role ARN also mint an ID token of legion-reader@
(iamcredentials generateIdToken, the broker's token on curl's stdin), into a 0600 file of the same
directory: the command gets GCLOUD_READER_ID_TOKEN_FILE, and under --aws-role the AWS CLI's web
identity settings and nothing else of AWS. The fake curl runs the real one against a stand-in for
the IAM Credentials API, so the header, the body and curl's handling of an answer are curl's own.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from gce_metadata_stub import STUB_BEARER, MetadataStub

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "scripts" / "gcloud-reader"
TOKEN = "fake-reader-access-token"
SDK_BIN = Path(os.environ.get("HOME", "/nonexistent")) / ".gcloud" / "google-cloud-sdk" / "bin"
ID_TOKEN = "fake-id-token-header.fake-id-token-payload.fake-id-token-signature"
GENERATE_ID_TOKEN = ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                     "legion-reader@theorem-agent-infra.iam.gserviceaccount.com:generateIdToken")
AZURE_AUDIENCE = "api://AzureADTokenExchange"
AWS_ROLE = "arn:aws:iam::390625802916:role/legion-reader"
REAL_CURL = shutil.which("curl", path="/usr/bin:/bin") or "/nonexistent/curl"
# Run by the command gcloud-reader gives it: prints the token as gcloud would, then lists the log
# files gcloud wrote under the configuration directory gcloud-reader made, and those holding the
# token, before the reader removes that directory on exit. A failed print leaves no token in
# "printed", which the test reads.
PRINT_TOKEN_AND_LIST_LOGS = (
    'gcloud auth print-access-token > "$LOG/printed"; '
    'find "$CLOUDSDK_CONFIG" -path "*/logs/*" -type f > "$LOG/log-files"; '
    'find "$CLOUDSDK_CONFIG" -path "*/logs/*" -type f -exec grep -lF "$FAKE_TOKEN" {} + > "$LOG/token-files"; '
    'exit 0'
)

# The fake agent-secrets client logs each argument on its own line and the broker URL it was given,
# then, unless AGENT_SECRETS_EXIT is set, exports the requested name (the first argument: the client
# takes the names before its flags) as the bare token and runs the command after `--`, as the
# client does.
AGENT_SECRETS = r"""#!/bin/bash
printf '%s\n' "$@" >> "$LOG/agent-secrets.argv"
printf '%s\n' "${AGENT_SECRETS_URL:-}" > "$LOG/agent-secrets.url"
[[ -z "${AGENT_SECRETS_EXIT:-}" ]] || exit "$AGENT_SECRETS_EXIT"
key=$1
while (( $# )) && [[ "$1" != -- ]]; do shift; done
shift
export "$key=$FAKE_TOKEN"
exec "$@"
"""

# A fake tool logs its argv, the environment gcloud-reader gave it, the token file's content, the
# bigqueryrc's path and mode, the boto file gsutil would read, the ID token file's content and mode,
# HOME, the AWS settings and which of the AWS credential variables are set.
TOOL = r"""#!/bin/bash
{
  printf 'argv %s\n' "$0 $*"
  printf 'token_file %s\n' "${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-}"
  printf 'token_file_mode %s\n' "$(stat -c %a "${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'token %s\n' "$(cat "${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'config %s\n' "${CLOUDSDK_CONFIG:-}"
  printf 'prompts %s\n' "${CLOUDSDK_CORE_DISABLE_PROMPTS:-}"
  printf 'impersonate %s\n' "${CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT:-}"
  printf 'env_metadata %s\n' "${METADATA_READ:-}"
  printf 'env_legion %s\n' "${LEGION_READ:-}"
  printf 'env_root_state %s\n' "${ROOT_STATE_READ:-}"
  printf 'file_logging %s\n' "${CLOUDSDK_CORE_DISABLE_FILE_LOGGING:-}"
  printf 'bigqueryrc %s\n' "${BIGQUERYRC:-}"
  printf 'bigqueryrc_mode %s\n' "$(stat -c %a "${BIGQUERYRC:-/nonexistent}" 2>/dev/null)"
  printf 'boto %s\n' "${BOTO_CONFIG:-}"
  printf 'boto_text %s\n' "$(tr '\n' '|' <"${BOTO_CONFIG:-/nonexistent}" 2>/dev/null)"
  printf 'id_token_file %s\n' "${GCLOUD_READER_ID_TOKEN_FILE:-}"
  printf 'id_token_file_mode %s\n' "$(stat -c %a "${GCLOUD_READER_ID_TOKEN_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'id_token %s\n' "$(cat "${GCLOUD_READER_ID_TOKEN_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'home %s\n' "${HOME:-}"
  printf 'home_is_dir %s\n' "$([[ -d "${HOME:-/nonexistent}" ]] && echo yes)"
  printf 'aws_role_arn %s\n' "${AWS_ROLE_ARN:-}"
  printf 'aws_web_identity_token_file %s\n' "${AWS_WEB_IDENTITY_TOKEN_FILE:-}"
  printf 'aws_role_session_name %s\n' "${AWS_ROLE_SESSION_NAME:-}"
  printf 'aws_region %s\n' "${AWS_REGION:-}"
  printf 'aws_config_file %s\n' "${AWS_CONFIG_FILE:-}"
  printf 'aws_config_size %s\n' "$(stat -c %s "${AWS_CONFIG_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'aws_shared_credentials_file %s\n' "${AWS_SHARED_CREDENTIALS_FILE:-}"
  printf 'aws_shared_credentials_size %s\n' "$(stat -c %s "${AWS_SHARED_CREDENTIALS_FILE:-/nonexistent}" 2>/dev/null)"
  printf 'aws_credentials_set %s\n' "$(for v in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE AWS_DEFAULT_PROFILE; do [[ ! -v $v ]] || printf '%s ' "$v"; done)"
} >> "$LOG/tool.log"
"""

# The fake curl logs each argument on its own line, then runs the real curl with the same arguments
# and stdin, the IAM Credentials API's address swapped for the stand-in's (IAMCREDENTIALS_STUB).
CURL = r"""#!/bin/bash
printf '%s\n' "$@" >> "$LOG/curl.argv"
api=https://iamcredentials.googleapis.com/
args=()
for a in "$@"; do
  [[ $a != "$api"* ]] || a="$IAMCREDENTIALS_STUB/${a#"$api"}"
  args+=("$a")
done
exec "$REAL_CURL" "${args[@]}"
"""


class BigQueryStub(http.server.ThreadingHTTPServer):
    """A stand-in for the BigQuery API that bq's --api names: it serves the SDK's own discovery
    document and an empty dataset list, and records the Authorization header of each request."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _BigQueryHandler)
        self.authorizations: list[str] = []

    @property
    def host(self) -> str:
        return f"{self.server_address[0]}:{self.server_address[1]}"

    @classmethod
    def start(cls) -> "BigQueryStub":
        server = cls()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _BigQueryHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        assert isinstance(self.server, BigQueryStub)
        self.server.authorizations.append(self.headers.get("Authorization", ""))
        path = self.path.split("?", 1)[0]
        if path == "/$discovery/rest":
            status, body = 200, (SDK_BIN.parent / "platform" / "bq" / "discovery_next" / "bigquery.json").read_bytes()
        elif re.fullmatch(r"/bigquery/v2/projects/[^/]+/datasets", path):
            status, body = 200, json.dumps({"kind": "bigquery#datasetList", "etag": "stub"}).encode()
        else:
            status, body = 404, b'{"error": {"code": 404, "message": "not found"}}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's name
        pass


class IamCredentialsStub(http.server.ThreadingHTTPServer):
    """A stand-in for the IAM Credentials API: it records each request's method, path,
    Authorization and Content-Type headers and body, and answers each with `status` and `body`."""

    daemon_threads = True

    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(("127.0.0.1", 0), _IamCredentialsHandler)
        self.status: int = status
        self.body: bytes = body
        self.requests: list[dict[str, str]] = []

    @property
    def url(self) -> str:
        return f"http://{self.server_address[0]}:{self.server_address[1]}"

    @classmethod
    def start(cls, status: int, body: bytes) -> "IamCredentialsStub":
        server = cls(status, body)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _IamCredentialsHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        assert isinstance(self.server, IamCredentialsStub)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "authorization": self.headers.get("Authorization", ""),
            "content_type": self.headers.get("Content-Type", ""),
            "body": body,
        })
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's name
        pass


def ttl_problems(script: Path, env_extra: dict[str, str] | None = None) -> list[str]:
    """Runs script as gcloud-reader for each --as, and returns what the client's argv lacks."""
    problems = []
    for as_args, key in (((), "METADATA_READ"), (("--as", "metadata"), "METADATA_READ"), (("--as", "legion"), "LEGION_READ"),
                         (("--as", "root-state"), "ROOT_STATE_READ")):
        with Fixture(script) as f:
            result = f.run(*as_args, "storage", "buckets", "list", env_extra=env_extra)
            argv = f.client_argv()
            if result.returncode != 0:
                problems.append(f"{as_args}: exit {result.returncode}: {result.stderr}")
            if "--ttl\n1h\n" not in "".join(a + "\n" for a in argv):
                problems.append(f"{as_args}: agent-secrets got no --ttl 1h: {argv}")
            names = argv[: next((i for i, a in enumerate(argv) if a.startswith("-")), len(argv))]
            if names != [key]:
                problems.append(f"{as_args}: agent-secrets did not ask for {key} alone: {argv}")
    return problems


def curlrc_problems(script: Path) -> list[str]:
    """Mints an ID token through script with a caller's ~/.curlrc that traces curl to a file, and
    returns what went wrong: a curl that reads it writes the request, with the broker's token in its
    Authorization header, and the answer, the ID token, to that file."""
    with Fixture(script) as f:
        trace = f.log / "curl-trace"
        (f.tmpdir / ".curlrc").write_text(f'trace-ascii = "{trace}"\n')
        result, requests = f.mint("--as", "legion", "--id-token", AZURE_AUDIENCE, "--", "gcloud", "info")
        problems = []
        if result.returncode != 0 or len(requests) != 1:
            problems.append(f"no mint: exit {result.returncode}, {len(requests)} requests: {result.stderr}")
        if trace.exists():
            text = trace.read_text()
            held = [name for name, token in (("the broker's token", TOKEN), ("the ID token", ID_TOKEN)) if token in text]
            problems.append(f"curl read the caller's ~/.curlrc and traced the mint to a file holding {held or 'no token'}")
    return problems


class Fixture:
    def __init__(self, script: Path) -> None:
        self.script = script

    def __enter__(self) -> "Fixture":
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.log = root / "log"
        self.tmpdir = root / "tmp"
        for d in (self.bin, self.log, self.tmpdir):
            d.mkdir()
        for name, body in (("agent-secrets", AGENT_SECRETS), ("gcloud", TOOL), ("bq", TOOL), ("gsutil", TOOL), ("aws", TOOL), ("curl", CURL)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return self

    def __exit__(self, *exc: object) -> None:
        self.tmp.cleanup()

    def run(self, *args: str, env_extra: dict[str, str] | None = None, reason: str | None = "INFRA-4748: the IAM policy of gs://theorem-build-io", drop: tuple[str, ...] = (), wrapper: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmpdir),
            "TMPDIR": str(self.tmpdir),
            "LOG": str(self.log),
            "FAKE_TOKEN": TOKEN,
            "DOTFILES_DIR": str(DOTFILES),
            "REAL_CURL": REAL_CURL,
        }
        if reason is not None:
            env["GCLOUD_READER_REASON"] = reason
        env.update(env_extra or {})
        for name in drop:
            env.pop(name, None)
        return subprocess.run([*wrapper, str(self.script), *args], env=env, capture_output=True, text=True, timeout=30)

    def mint(self, *args: str, status: int = 200, body: bytes | None = None, env_extra: dict[str, str] | None = None, **kwargs: Any) -> tuple[subprocess.CompletedProcess[str], list[dict[str, str]]]:
        """Runs gcloud-reader with curl's calls to the IAM Credentials API sent to a stand-in that
        answers status and body (by default an ID token), and returns the result and the requests."""
        iam = IamCredentialsStub.start(status, json.dumps({"token": ID_TOKEN}).encode() if body is None else body)
        try:
            result = self.run(*args, env_extra={"IAMCREDENTIALS_STUB": iam.url, **(env_extra or {})}, **kwargs)
        finally:
            iam.stop()
        return result, list(iam.requests)

    def client_argv(self) -> list[str]:
        path = self.log / "agent-secrets.argv"
        return path.read_text().splitlines() if path.exists() else []

    def curl_argv(self) -> list[str]:
        path = self.log / "curl.argv"
        return path.read_text().splitlines() if path.exists() else []

    def tool_log(self) -> dict[str, str]:
        path = self.log / "tool.log"
        if not path.exists():
            return {}
        return dict(line.split(" ", 1) if " " in line else (line, "") for line in path.read_text().splitlines())

    def leftovers(self) -> list[str]:
        return [p.name for p in self.tmpdir.iterdir() if p.name.startswith("gcloud-reader.")]


class GcloudReaderTest(unittest.TestCase):
    def test_asks_for_metadata_read_by_default_with_an_hour_and_the_reason(self) -> None:
        self.assertEqual(ttl_problems(SCRIPT), [])
        with Fixture(SCRIPT) as f:
            f.run("storage", "buckets", "list")
            argv = f.client_argv()
            self.assertEqual(argv[: argv.index("--")], ["METADATA_READ", "--ttl", "1h", "--reason", "INFRA-4748: the IAM policy of gs://theorem-build-io"])

    def test_as_legion_asks_for_legion_read(self) -> None:
        with Fixture(SCRIPT) as f:
            result = f.run("--as", "legion", "--", "gcloud", "organizations", "get-iam-policy", "123456789012")
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = f.client_argv()
            self.assertEqual(argv[0], "LEGION_READ")
            self.assertNotIn("METADATA_READ", argv)

    def test_as_root_state_asks_for_root_state_read_with_the_reason(self) -> None:
        """--as root-state asks for ROOT_STATE_READ alone, a token of root-state-reader@theorem-agent-root that
        reads the objects of gs://theorem-agent-root-pulumi-state, with an hour and the caller's reason."""
        reason = "INFRA-5373: the object list of gs://theorem-agent-root-pulumi-state"
        with Fixture(SCRIPT) as f:
            result = f.run("--as", "root-state", "--", "gcloud", "storage", "ls", "gs://theorem-agent-root-pulumi-state", reason=reason)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = f.client_argv()
            self.assertEqual(argv[: argv.index("--")], ["ROOT_STATE_READ", "--ttl", "1h", "--reason", reason])
            self.assertNotIn("METADATA_READ", argv)
            self.assertNotIn("LEGION_READ", argv)
            log = f.tool_log()
            self.assertRegex(log["argv"], r"/gcloud storage ls gs://theorem-agent-root-pulumi-state$")
            self.assertEqual(log["token"], TOKEN)
            self.assertEqual(log["env_root_state"], "", "the command still holds ROOT_STATE_READ")
            self.assertEqual(f.curl_argv(), [], "--as root-state minted an ID token")

    def test_the_client_gets_broker_env_s_url_when_the_caller_has_none(self) -> None:
        """A unit may lack AGENT_SECRETS_URL, an eval kernel has it only if its omp had it, and the client refuses without one."""
        committed = (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].split()[0]
        with Fixture(SCRIPT) as f:
            result = f.run("storage", "buckets", "list")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((f.log / "agent-secrets.url").read_text().strip(), committed)
        with Fixture(SCRIPT) as f:
            result = f.run("storage", "buckets", "list", env_extra={"AGENT_SECRETS_URL": "https://broker.example.test"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((f.log / "agent-secrets.url").read_text().strip(), "https://broker.example.test")

    def test_the_client_gets_broker_env_s_url_with_no_dotfiles_dir_and_no_dotfiles_in_home(self) -> None:
        """A pod of Sami's image keeps the dotfiles at /opt/sami/dotfiles and has no ~/.dotfiles, and an eval kernel has
        DOTFILES_DIR only if its omp has it: the script still loads broker-url.sh and the broker.env of its own checkout."""
        committed = (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].split()[0]
        with Fixture(SCRIPT) as f:
            self.assertFalse((f.tmpdir / ".dotfiles").exists())
            result = f.run("storage", "buckets", "list", drop=("DOTFILES_DIR",))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((f.log / "agent-secrets.url").read_text().strip(), committed)

    def test_a_copy_without_the_ttl_fails_the_ttl_check(self) -> None:
        """The negative control of the --ttl case: the broker refuses a request with no lifetime."""
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "gcloud-reader"
            text = SCRIPT.read_text()
            stripped = re.sub(r" --ttl 1h", "", text)
            self.assertNotEqual(stripped, text, "the script holds no ' --ttl 1h' to remove")
            copy.write_text(stripped)
            copy.chmod(0o755)
            self.assertTrue(any("no --ttl 1h" in p for p in ttl_problems(copy)))

    def test_another_as_exits_2_before_any_call(self) -> None:
        with Fixture(SCRIPT) as f:
            result = f.run("--as", "other", "storage", "buckets", "list")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--as", result.stderr)
            self.assertEqual(f.client_argv(), [])
            self.assertEqual(f.tool_log(), {})

    def test_no_reason_exits_2_before_any_call(self) -> None:
        for as_args in ((), ("--as", "metadata"), ("--as", "legion"), ("--as", "root-state")):
            for reason in (None, ""):
                with self.subTest(as_args=as_args, reason=reason), Fixture(SCRIPT) as f:
                    result = f.run(*as_args, "storage", "buckets", "list", reason=reason)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("gcloud-reader: set GCLOUD_READER_REASON", result.stderr, "refused for another reason than the missing reason")
                    self.assertEqual(f.client_argv(), [])
                    self.assertEqual(f.tool_log(), {})

    def test_help_and_no_command_ask_nothing(self) -> None:
        with Fixture(SCRIPT) as f:
            help_ = f.run("--help")
            self.assertEqual(help_.returncode, 0)
            self.assertIn("--id-token", help_.stdout)
            self.assertIn("--aws-role", help_.stdout)
            self.assertIn("root-state", help_.stdout)
            self.assertEqual(f.run().returncode, 2)
            self.assertEqual(f.run("--as", "legion").returncode, 2)
            self.assertEqual(f.run("--as", "legion", "--id-token", AZURE_AUDIENCE).returncode, 2)
            self.assertEqual(f.run("--as", "legion", "--aws-role", AWS_ROLE, "--").returncode, 2)
            self.assertEqual(f.client_argv(), [])

    def test_a_refused_release_stops_before_any_call(self) -> None:
        with Fixture(SCRIPT) as f:
            result = f.run("storage", "buckets", "list", env_extra={"AGENT_SECRETS_EXIT": "1"})
            self.assertEqual(result.returncode, 1)
            self.assertEqual(f.tool_log(), {})
            result = f.run("storage", "buckets", "list", env_extra={"AGENT_SECRETS_EXIT": "77"})
            self.assertEqual(result.returncode, 77)
            self.assertEqual(f.tool_log(), {})

    def test_the_token_reaches_the_command_in_a_file_and_in_no_argv(self) -> None:
        with Fixture(SCRIPT) as f:
            result = f.run("storage", "buckets", "get-iam-policy", "gs://theorem-build-io")
            self.assertEqual(result.returncode, 0, result.stderr)
            log = f.tool_log()
            self.assertEqual(log["token"], TOKEN, "the released token is written as it is, with no newline")
            self.assertEqual(log["token_file_mode"], "600")
            self.assertEqual(Path(log["bigqueryrc"]).parent, Path(log["token_file"]).parent, "the bigqueryrc is not in the removed directory")
            self.assertEqual(log["bigqueryrc_mode"], "600")
            self.assertTrue(log["config"].startswith(str(f.tmpdir) + "/gcloud-reader."), log["config"])
            self.assertEqual(log["prompts"], "1")
            self.assertEqual(log["impersonate"], "")
            self.assertEqual(log["env_metadata"], "", "the command still holds METADATA_READ")
            self.assertNotIn(TOKEN, log["argv"])
            self.assertNotIn(TOKEN, "\n".join(f.client_argv()))
            self.assertNotIn(TOKEN, result.stdout + result.stderr)
            self.assertEqual(f.curl_argv(), [], "a read with neither --id-token nor --aws-role minted an ID token")
            self.assertEqual(log["id_token_file"], "")
            self.assertEqual(log["home"], str(f.tmpdir))
            self.assertEqual(log["aws_role_arn"], "")

    def test_a_first_word_that_is_no_command_runs_gcloud(self) -> None:
        with Fixture(SCRIPT) as f:
            f.run("storage", "buckets", "list")
            self.assertRegex(f.tool_log()["argv"], r"/gcloud storage buckets list$")
        with Fixture(SCRIPT) as f:
            f.run("--as", "legion", "--", "bq", "--project_id=theorem-agent-infra", "ls")
            self.assertRegex(f.tool_log()["argv"], r"/bq --project_id=theorem-agent-infra ls$")

    def test_gsutil_reads_no_boto_file_that_names_the_metadata_server(self) -> None:
        """gsutil cannot use the token file, and a Google VM's /etc/boto.cfg names the metadata
        server's account ([GoogleCompute] service_account = default), so `gcloud-reader gsutil ...`
        ran as the box (2026-11-20, a fake token still listed a bucket). The SDK's gsutil wrapper reads
        BOTO_CONFIG in place of /etc/boto.cfg and ~/.boto (bin/bootstrapping/gsutil.py); gsutil gets an
        empty one of gcloud-reader's directory, whatever the caller set, so it runs anonymous."""
        with Fixture(SCRIPT) as f:
            caller = f.tmpdir / "boto.cfg"
            caller.write_text("[GoogleCompute]\nservice_account = default\n")
            result = f.run("gsutil", "ls", "gs://theorem-build-io", env_extra={"BOTO_CONFIG": str(caller)})
            self.assertEqual(result.returncode, 0, result.stderr)
            log = f.tool_log()
            self.assertEqual(Path(log["boto"]).parent, Path(log["token_file"]).parent, log["boto"])
            self.assertEqual(log["boto_text"], "")

    def test_the_directory_is_gone_after_exit(self) -> None:
        with Fixture(SCRIPT) as f:
            f.run("storage", "buckets", "list")
            token_file = Path(f.tool_log()["token_file"])
            self.assertFalse(token_file.parent.exists(), token_file.parent)
            self.assertEqual(f.leftovers(), [])
        with Fixture(SCRIPT) as f:
            failing = f.bin / "gcloud"
            failing.write_text(TOOL + "exit 3\n")
            result = f.run("storage", "buckets", "list")
            self.assertEqual(result.returncode, 3)
            self.assertEqual(f.leftovers(), [])

    def test_the_command_runs_with_file_logging_off(self) -> None:
        """gcloud copies a command's output into a log file under CLOUDSDK_CONFIG/logs, so a printed
        token lands on disk (dispatch://INFRA-4824). The command runs with file logging off, whatever
        the caller set."""
        for caller in ({}, {"CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "false"}):
            with self.subTest(caller=caller), Fixture(SCRIPT) as f:
                result = f.run("auth", "print-access-token", env_extra=caller)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(f.tool_log()["file_logging"], "true")

    @unittest.skipUnless((SDK_BIN / "gcloud").is_file(), "no Google Cloud SDK at ~/.gcloud")
    def test_the_real_gcloud_writes_no_log_file(self) -> None:
        with Fixture(SCRIPT) as f:
            result = f.run("sh", "-c", PRINT_TOKEN_AND_LIST_LOGS,
                           env_extra={"PATH": f"{SDK_BIN}:{f.bin}:/usr/bin:/bin"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((f.log / "printed").read_text().strip(), TOKEN, "gcloud printed no token")
            self.assertEqual((f.log / "token-files").read_text(), "", "a log file holds the token")
            self.assertEqual((f.log / "log-files").read_text(), "", "gcloud wrote a log file")

    def run_real_bq(self, f: Fixture, *args: str, gcloud: str) -> tuple[subprocess.CompletedProcess[str], list[str], list[str]]:
        """Runs the SDK's real bq through gcloud-reader against a stand-in metadata server for the
        box and a stand-in BigQuery API (bq's --api), and returns the result, the Authorization
        header of each API request, and the metadata paths read. With gcloud="fails", the gcloud bq
        calls for its configuration exits 1 and prints nothing, as the gcloud shim's snap gcloud did
        when bq called it on a dev box (2026-11-20); with gcloud="sdk" it is the SDK's own."""
        metadata = MetadataStub.start()
        self.addCleanup(metadata.stop)
        api = BigQueryStub.start()
        self.addCleanup(api.stop)
        first = SDK_BIN
        if gcloud == "fails":
            first = f.bin.parent / "failing-gcloud"
            first.mkdir()
            (first / "gcloud").write_text("#!/bin/sh\nexit 1\n")
            (first / "gcloud").chmod(0o755)
        args = tuple(a.replace("API", f"http://{api.host}") for a in args)
        result = f.run(*args, env_extra={
            "PATH": f"{first}:{SDK_BIN}:{f.bin}:/usr/bin:/bin",
            "GCE_METADATA_HOST": metadata.host,
            "GCE_METADATA_ROOT": metadata.host,
            "GCE_METADATA_IP": metadata.host,
        })
        return result, list(api.authorizations), list(metadata.requests)

    @unittest.skipUnless((SDK_BIN / "bq").is_file(), "no Google Cloud SDK at ~/.gcloud")
    def test_the_real_bq_runs_as_the_token_and_not_as_the_metadata_server(self) -> None:
        """On a Google VM the SDK's bq wrapper takes the metadata server's account for the active
        one and hands bq --use_gce_service_account; bq used the token file only when its own call
        to gcloud for the configuration answered, so under the gcloud shim it ran as the box
        (2026-11-20: SESSION_USER() named the box's account under --as legion). Every request bq
        sends carries the released token, and bq asks the metadata server for no token: under either
        --as, from sh -c (which no first-word check sees), with the legacy auth library, and when
        bq's gcloud answers too."""
        bq = ("bq", "--api=API", "--project_id=example-project", "ls")
        cases = {
            "--as metadata": (bq, "fails"),
            "--as legion": (("--as", "legion", "--", *bq), "fails"),
            "sh -c": (("sh", "-c", 'exec "$@"', "sh", *bq), "fails"),
            "--nouse_google_auth": (("bq", "--nouse_google_auth", *bq[1:]), "fails"),
            "gcloud answers": (bq, "sdk"),
        }
        for name, (args, gcloud) in cases.items():
            with self.subTest(name), Fixture(SCRIPT) as f:
                result, authorizations, metadata_reads = self.run_real_bq(f, *args, gcloud=gcloud)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(authorizations, "bq sent the BigQuery API no request")
                self.assertNotIn(f"Bearer {STUB_BEARER}", authorizations, "bq ran as the metadata server's account")
                self.assertEqual(set(authorizations), {f"Bearer {TOKEN}"})
                self.assertEqual([p for p in metadata_reads if "/token" in p], [], "bq asked the metadata server for a token")

    @unittest.skipUnless((SDK_BIN / "bq").is_file(), "no Google Cloud SDK at ~/.gcloud")
    def test_the_real_bq_fails_rather_than_run_as_the_metadata_server(self) -> None:
        """A caller's own --bigqueryrc replaces the one that carries the token; with no gcloud to
        give bq a token either, bq fails, and asks neither the API nor the metadata server as the
        box."""
        with Fixture(SCRIPT) as f:
            empty_rc = f.tmpdir / "caller-bigqueryrc"
            empty_rc.write_text("")
            result, authorizations, metadata_reads = self.run_real_bq(
                f, "bq", f"--bigqueryrc={empty_rc}", "--api=API", "--project_id=example-project", "ls", gcloud="fails")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn(f"Bearer {STUB_BEARER}", authorizations, "bq ran as the metadata server's account")
            self.assertEqual([p for p in metadata_reads if "/token" in p], [], "bq asked the metadata server for a token")

    def test_id_token_asks_generate_id_token_for_the_audience_with_the_broker_token_on_stdin(self) -> None:
        """--id-token POSTs {"audience", "includeEmail": true} to legion-reader@'s generateIdToken,
        with the broker's token in an Authorization header that curl reads from stdin, not argv."""
        for audience in (AZURE_AUDIENCE, 'https://example.test/a "quoted" \\ audience'):
            with self.subTest(audience=audience), Fixture(SCRIPT) as f:
                result, requests = f.mint("--as", "legion", "--id-token", audience, "--", "gcloud", "info")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(f.client_argv()[:3], ["LEGION_READ", "--ttl", "1h"])
                self.assertEqual(len(requests), 1, requests)
                request = requests[0]
                self.assertEqual(request["method"], "POST")
                self.assertEqual(request["path"], GENERATE_ID_TOKEN.removeprefix("https://iamcredentials.googleapis.com"))
                self.assertEqual(request["authorization"], f"Bearer {TOKEN}")
                self.assertEqual(request["content_type"], "application/json")
                self.assertEqual(json.loads(request["body"]), {"audience": audience, "includeEmail": True})
                argv = f.curl_argv()
                self.assertIn(GENERATE_ID_TOKEN, argv)
                self.assertNotIn(TOKEN, "\n".join(argv))
                self.assertTrue(any(a in ("-K", "--config") and b == "-" for a, b in zip(argv, argv[1:])), f"curl reads no config from stdin: {argv}")

    def test_id_token_reaches_the_command_in_a_0600_file_of_the_removed_directory(self) -> None:
        with Fixture(SCRIPT) as f:
            result, _ = f.mint("--as", "legion", "--id-token", AZURE_AUDIENCE, "--", "gcloud", "info")
            self.assertEqual(result.returncode, 0, result.stderr)
            log = f.tool_log()
            id_token_file = Path(log["id_token_file"])
            self.assertEqual(id_token_file, Path(log["token_file"]).parent / "id-token")
            self.assertEqual(log["id_token"], ID_TOKEN, "the minted token is written as it is, with no newline")
            self.assertEqual(log["id_token_file_mode"], "600")
            self.assertEqual(log["token"], TOKEN, "the command lost the access token file")
            self.assertEqual(log["aws_role_arn"], "", "--id-token gave the command AWS settings")
            self.assertEqual(log["home"], str(f.tmpdir), "--id-token moved HOME")
            self.assertNotIn(ID_TOKEN, log["argv"])
            self.assertNotIn(ID_TOKEN, result.stdout + result.stderr)
            self.assertNotIn(TOKEN, result.stdout + result.stderr)
            self.assertFalse(id_token_file.parent.exists(), id_token_file.parent)
            self.assertEqual(f.leftovers(), [])

    def test_aws_role_gives_the_aws_cli_the_web_identity_token_alone(self) -> None:
        """--aws-role mints for sts.amazonaws.com and gives the command the role, the token file, a
        session name and a region, a HOME and empty AWS config and credentials files in the removed
        directory (the AWS CLI's ~/.aws/cli/cache goes there), and none of the caller's AWS
        credential variables, so the AWS CLI assumes the role from the token alone."""
        caller = {"AWS_ACCESS_KEY_ID": "AKIACALLER", "AWS_SECRET_ACCESS_KEY": "caller-secret", "AWS_SESSION_TOKEN": "caller-session",
                  "AWS_PROFILE": "caller", "AWS_DEFAULT_PROFILE": "caller"}
        with Fixture(SCRIPT) as f:
            result, requests = f.mint("--as", "legion", "--aws-role", AWS_ROLE, "--", "aws", "sts", "get-caller-identity",
                                      env_extra=caller, reason="INFRA-4518: the caller identity of the legion-reader role")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(f.client_argv()[:3], ["LEGION_READ", "--ttl", "1h"])
            self.assertEqual([json.loads(r["body"]) for r in requests], [{"audience": "sts.amazonaws.com", "includeEmail": True}])
            log = f.tool_log()
            directory = Path(log["token_file"]).parent
            self.assertRegex(log["argv"], r"/aws sts get-caller-identity$")
            self.assertEqual(log["aws_role_arn"], AWS_ROLE)
            self.assertEqual(log["aws_web_identity_token_file"], str(directory / "id-token"))
            self.assertEqual(log["id_token_file"], log["aws_web_identity_token_file"])
            self.assertEqual(log["id_token"], ID_TOKEN)
            self.assertEqual(log["id_token_file_mode"], "600")
            self.assertEqual(log["aws_role_session_name"], "INFRA-4518")
            self.assertEqual(log["aws_region"], "us-west-2")
            self.assertEqual(log["home"], str(directory / "home"))
            self.assertEqual(log["home_is_dir"], "yes")
            for name in ("aws_config", "aws_shared_credentials"):
                self.assertEqual(Path(log[f"{name}_file"]).parent, directory, log[f"{name}_file"])
                self.assertEqual(log[f"{name}_size"], "0", name)
            self.assertEqual(log["aws_credentials_set"].split(), [], "the command still holds the caller's AWS credentials")
            self.assertNotIn(ID_TOKEN, result.stdout + result.stderr)
            self.assertFalse(directory.exists(), directory)
            self.assertEqual(f.leftovers(), [])
        with Fixture(SCRIPT) as f:
            result, _ = f.mint("--as", "legion", "--aws-role", AWS_ROLE, "--", "aws", "sts", "get-caller-identity",
                               env_extra={"AWS_REGION": "eu-west-1"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(f.tool_log()["aws_region"], "eu-west-1", "the caller's AWS_REGION was replaced")

    def test_the_aws_session_name_is_the_reason_s_issue_key(self) -> None:
        """AWS takes a session name of 2 to 64 of [A-Za-z0-9+=,.@_-]: the reason up to its first
        ':', other characters dropped, cut to 64; a reason with no ':' or with a key too short after
        that names the session gcloud-reader."""
        cases = {
            "INFRA-4518: the caller identity": "INFRA-4518",
            "INFRA-1: one: two": "INFRA-1",
            "LINUX 2221/b: a read": "LINUX2221b",
            f"{'K' * 70}: a read": "K" * 64,
            "a+b=c,d.e@f_g-h: a read": "a+b=c,d.e@f_g-h",
            "X: a read": "gcloud-reader",
            "%%: a read": "gcloud-reader",
            ": a read": "gcloud-reader",
            "no issue key": "gcloud-reader",
        }
        for reason, name in cases.items():
            with self.subTest(reason=reason), Fixture(SCRIPT) as f:
                result, _ = f.mint("--as", "legion", "--aws-role", AWS_ROLE, "--", "aws", "sts", "get-caller-identity", reason=reason)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(f.tool_log()["aws_role_session_name"], name)

    def test_id_token_and_aws_role_exit_2_before_any_call_without_as_legion_or_together(self) -> None:
        command = ("--", "gcloud", "info")
        cases = {
            "--id-token under the default --as": ("--id-token", AZURE_AUDIENCE, *command),
            "--as metadata --id-token": ("--as", "metadata", "--id-token", AZURE_AUDIENCE, *command),
            "--as metadata --aws-role": ("--as", "metadata", "--aws-role", AWS_ROLE, *command),
            "--as root-state --id-token": ("--as", "root-state", "--id-token", AZURE_AUDIENCE, *command),
            "--as root-state --aws-role": ("--as", "root-state", "--aws-role", AWS_ROLE, *command),
            "--id-token before --as metadata": ("--id-token", AZURE_AUDIENCE, "--as", "metadata", *command),
            "both": ("--as", "legion", "--id-token", AZURE_AUDIENCE, "--aws-role", AWS_ROLE, *command),
            "both, the other way round": ("--as", "legion", "--aws-role", AWS_ROLE, "--id-token", AZURE_AUDIENCE, *command),
            "an empty audience": ("--as", "legion", "--id-token", "", *command),
            "an empty role": ("--as", "legion", "--aws-role", "", *command),
            "--id-token with no value": ("--as", "legion", "--id-token"),
        }
        for name, args in cases.items():
            with self.subTest(name), Fixture(SCRIPT) as f:
                result, requests = f.mint(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue(result.stderr, "no word on what was wrong")
                self.assertEqual(f.client_argv(), [], "the broker was asked")
                self.assertEqual(f.curl_argv(), [])
                self.assertEqual(requests, [])
                self.assertEqual(f.tool_log(), {})

    def test_a_refused_or_empty_mint_runs_no_command_and_prints_no_token(self) -> None:
        denied = json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED",
                                       "message": "Permission 'iam.serviceAccounts.getOpenIdToken' denied on resource (or it may not exist)."}}).encode()
        cases = {
            "denied": (403, denied),
            "a server error": (500, b'{"error": {"code": 500, "message": "internal"}}'),
            "no token": (200, b"{}"),
            "an empty token": (200, b'{"token": ""}'),
            "the token under another name": (200, json.dumps({"accessToken": ID_TOKEN}).encode()),
            "not JSON": (200, ID_TOKEN.encode()),
        }
        for name, (status, body) in cases.items():
            for flag, value in (("--id-token", AZURE_AUDIENCE), ("--aws-role", AWS_ROLE)):
                with self.subTest(name, flag=flag), Fixture(SCRIPT) as f:
                    result, requests = f.mint("--as", "legion", flag, value, "--", "gcloud", "info", status=status, body=body)
                    self.assertEqual(len(requests), 1, requests)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("generateIdToken", result.stderr)
                    if status == 403:
                        self.assertIn("serviceAccountOpenIdTokenCreator", result.stderr)
                    self.assertEqual(f.tool_log(), {}, "the command ran")
                    self.assertNotIn(ID_TOKEN, result.stdout + result.stderr)
                    self.assertNotIn(TOKEN, result.stdout + result.stderr)
                    self.assertEqual(f.leftovers(), [])

    def test_the_mint_reads_no_curlrc_of_the_caller(self) -> None:
        self.assertEqual(curlrc_problems(SCRIPT), [])

    def test_a_copy_whose_curl_reads_the_curlrc_fails_the_curlrc_check(self) -> None:
        """The negative control of the ~/.curlrc case: curl reads it unless -q is its first argument."""
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "gcloud-reader"
            text = SCRIPT.read_text()
            stripped = text.replace("curl -q ", "curl ")
            self.assertNotEqual(stripped, text, "the script holds no 'curl -q ' to change")
            copy.write_text(stripped)
            copy.chmod(0o755)
            self.assertTrue(any("curlrc" in p for p in curlrc_problems(copy)))

    @unittest.skipUnless(shutil.which("strace"), "no strace")
    def test_no_token_is_in_any_argument_list(self) -> None:
        """Every program gcloud-reader, the fake client and fake curl, and the command start, traced:
        no argument list holds the broker's token or the ID token. The controls: the trace holds
        curl's argument list, and a command that puts the ID token in one shows in the trace."""
        strace = shutil.which("strace") or "strace"

        def traced(f: Fixture, *args: str) -> str:
            trace = f.log / "execve.trace"
            result, _ = f.mint(*args, wrapper=(strace, "-f", "-qq", "-e", "trace=execve", "-s", "65536", "-o", str(trace)))
            self.assertEqual(result.returncode, 0, result.stderr)
            return trace.read_text()

        for flag, value, command in (("--id-token", AZURE_AUDIENCE, ("gcloud", "info")),
                                     ("--aws-role", AWS_ROLE, ("aws", "sts", "get-caller-identity"))):
            with self.subTest(flag), Fixture(SCRIPT) as f:
                text = traced(f, "--as", "legion", flag, value, "--", *command)
                self.assertIn(f'execve("{REAL_CURL}"', text, "the trace holds no run of curl")
                self.assertIn(GENERATE_ID_TOKEN, text, "the trace holds no curl argument list")
                self.assertNotIn(TOKEN, text)
                self.assertNotIn(ID_TOKEN, text)
        with Fixture(SCRIPT) as f:
            text = traced(f, "--as", "legion", "--id-token", AZURE_AUDIENCE, "--",
                          "sh", "-c", '/bin/echo "$(cat "$GCLOUD_READER_ID_TOKEN_FILE")" >/dev/null')
            self.assertIn(ID_TOKEN, text, "the trace misses an ID token in an argument list")


if __name__ == "__main__":
    unittest.main()
