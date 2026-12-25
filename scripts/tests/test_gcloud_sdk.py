#!/usr/bin/env python3
"""installers/gcloud-sdk.sh turns gcloud's file logging off in the SDK it installs and in each
configuration of the configuration directory (dispatch://INFRA-4824).

gcloud copies a command's output into a log file under its configuration directory's logs/, so a
token it prints lands on disk. docker-credential-gcloud runs the SDK's own gcloud by path, past
shims/gcloud, so the installer sets the installation property, which every caller of the SDK reads
whatever its environment. A Google VM's snap gcloud reads no property of this SDK, so the installer
also sets the property in each named configuration, which every gcloud reading that directory reads.

Technique: the real installer against a stand-in SDK under a scratch HOME. The stand-in gcloud logs
its argv, answers `version` with the installer's pinned version (so nothing is downloaded), writes
the property line a `--configuration <name> config set` asks for and the kubeconfig
`get-credentials` asks for; a stand-in kubectl logs its argv and answers the context reads. The
metadata host is a closed port, so the Google VM branch (sudo) never runs.
"""

from __future__ import annotations

import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "gcloud-sdk.sh"
_pin = re.search(r"^GCLOUD_SDK_VERSION=(\S+)$", INSTALLER.read_text(), re.M)
assert _pin, f"{INSTALLER} pins no GCLOUD_SDK_VERSION"
VERSION = _pin.group(1)

GCLOUD = r"""#!/bin/bash
printf '%s\n' "$*" >> "$LOG/gcloud.argv"
case "$1" in
  version) echo "$STUB_VERSION" ;;
  container)
    server=https://203.0.113.10 ca=stub-ca
    [[ "$*" != *--dns-endpoint* ]] || { server="https://$4-fixture.gke.goog"; ca=; }
    printf '%s\t%s\t%s\n' "gke_${8}_${6}_$4" "$server" "$ca" > "$KUBECONFIG" ;;
  --configuration)
    [[ "${*:3}" == "config set core/disable_file_logging true" ]] &&
      printf 'disable_file_logging = true\n' >> "${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/configurations/config_$2" ;;
esac
"""
# STUB_CONTEXT is the current context it answers; unset, a context is current already. A
# kubeconfig of this stand-in is one line per context: its name, its server and its CA, tab
# separated, which is what the installer reads and writes through kubectl.
KUBECTL = r"""#!/bin/bash
printf '%s\n' "$*" >> "$LOG/kubectl.argv"
entries() {
  local file IFS=:
  for file in ${KUBECONFIG-}; do
    [ ! -s "$file" ] || cat -- "$file"
  done
  return 0
}
first_of_each() { awk -F'\t' '!seen[$1]++'; }
rewrite() {
  local result
  result=$(mktemp)
  awk -F'\t' -v OFS='\t' -v name="$1" -v field="$2" -v value="$3" \
    '$1 == name {$field = value} {print}' "$KUBECONFIG" > "$result"
  mv -f -- "$result" "$KUBECONFIG"
}
case "$*" in
  "config current-context") echo "${STUB_CONTEXT-stub-context}" ;;
  "config get-contexts -o name") entries | first_of_each | cut -f1 ;;
  "config view --flatten") entries | first_of_each ;;
  "config view -o jsonpath="*)
    [[ "$*" =~ @\.name==\'([^\']+)\' ]] &&
      entries | first_of_each | awk -F'\t' -v name="${BASH_REMATCH[1]}" '$1 == name {printf "%s", $2}' ;;
  "config set-cluster "*) rewrite "$3" 2 "${4#--server=}" ;;
  "config unset clusters."*)
    name=${3#clusters.}
    rewrite "${name%.certificate-authority*}" 3 '' ;;
esac
"""


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class GcloudSdkInstallerTest(unittest.TestCase):
    home: Path
    log: Path
    env: dict[str, str]

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "home"
        self.log = root / "log"
        self.log.mkdir()
        (root / "tmp").mkdir()
        sdk_bin = self.home / ".gcloud" / "google-cloud-sdk" / "bin"
        executable(sdk_bin / "gcloud", GCLOUD)
        executable(sdk_bin / "gke-gcloud-auth-plugin", "#!/bin/sh\n")
        executable(sdk_bin / "docker-credential-gcloud", "#!/bin/sh\n")
        executable(root / "bin" / "kubectl", KUBECTL)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{root / 'bin'}:/usr/bin:/bin",
            "TMPDIR": str(root / "tmp"),
            "LOG": str(self.log),
            "STUB_VERSION": VERSION,
            "GCE_METADATA_HOST": "127.0.0.1:9",
        }

    def run_installer(self) -> list[str]:
        result = subprocess.run(["bash", str(INSTALLER)], env=self.env, capture_output=True, text=True,
                                timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return (self.log / "gcloud.argv").read_text().splitlines()

    def test_the_installation_turns_file_logging_off_before_any_other_gcloud_command(self) -> None:
        for run in ("first", "again"):
            with self.subTest(run=run):
                (self.log / "gcloud.argv").unlink(missing_ok=True)
                calls = self.run_installer()
                # The pinned-version read comes first; every command after it runs with logging off.
                first_other = next(i for i, call in enumerate(calls) if not call.startswith("version "))
                self.assertEqual(calls[first_other], "config set --installation core/disable_file_logging true")

    def test_each_configuration_turns_file_logging_off_once(self) -> None:
        for where in ("default directory", "CLOUDSDK_CONFIG"):
            with self.subTest(where=where):
                (self.log / "gcloud.argv").unlink(missing_ok=True)
                if where == "CLOUDSDK_CONFIG":
                    config_dir = self.home.parent / "elsewhere"
                    self.env["CLOUDSDK_CONFIG"] = str(config_dir)
                else:
                    config_dir = self.home / ".config" / "gcloud"
                configurations = config_dir / "configurations"
                configurations.mkdir(parents=True)
                (configurations / "config_box").write_text("[core]\naccount = box@example.com\n")
                (configurations / "config_default").write_text("")
                (configurations / "config_set").write_text("[core]\ndisable_file_logging = true\n")
                (configurations / "notes").write_text("not a configuration\n")
                calls = self.run_installer()
                installation = calls.index("config set --installation core/disable_file_logging true")
                per_configuration = [i for i, call in enumerate(calls) if call.startswith("--configuration ")]
                self.assertEqual(sorted(calls[i] for i in per_configuration), [
                    "--configuration box config set core/disable_file_logging true",
                    "--configuration default config set core/disable_file_logging true",
                ])
                self.assertTrue(all(i > installation for i in per_configuration), calls)
                self.assertIn("account = box@example.com", (configurations / "config_box").read_text())
                # A second run finds the property in every configuration and sets nothing.
                (self.log / "gcloud.argv").unlink()
                again = self.run_installer()
                self.assertEqual([call for call in again if call.startswith("--configuration ")], [])

    def test_the_multikueue_manager_gets_a_context_and_dispatch_stays_the_default(self) -> None:
        """A box creates its build and grade Jobs on the manager theorem-multikueue, so
        the installer writes the manager's context beside the others. A kubeconfig with no current context still
        gets dispatch's: the manager runs no pod, so a bare read of a Job's pods there would find none."""
        self.env["STUB_CONTEXT"] = ""
        calls = self.run_installer()
        self.assertIn("container clusters get-credentials theorem-multikueue --location us-central1"
                      " --project theorem-agent-infra --dns-endpoint", calls)
        self.assertTrue((self.home / ".kube" / "config.d" / "theorem-multikueue").is_file())
        kubectl = (self.log / "kubectl.argv").read_text().splitlines()
        self.assertIn("config use-context gke_theorem-agent-infra_us-west1_dispatch", kubectl)

    def entry(self, cluster: str) -> list[str]:
        line = (self.home / ".kube" / "config.d" / cluster).read_text().rstrip("\n")
        return line.split("\t")

    def test_the_manager_and_central_contexts_name_their_dns_endpoints(self) -> None:
        """theorem-multikueue's and theorem-us-central1's public IP endpoints are being closed
        (dispatch://INFRA-9449), so their contexts name the DNS endpoint, which serves a
        certificate a public root signs and so carries no cluster CA. dispatch and
        grade-us-west1 keep the address and the CA they have."""
        calls = self.run_installer()
        for cluster, location in (("theorem-multikueue", "us-central1"), ("theorem-us-central1", "us-central1")):
            with self.subTest(cluster=cluster):
                self.assertIn(f"container clusters get-credentials {cluster} --location {location}"
                              " --project theorem-agent-infra --dns-endpoint", calls)
                self.assertEqual(self.entry(cluster), [f"gke_theorem-agent-infra_{location}_{cluster}",
                                                       f"https://{cluster}-fixture.gke.goog", ""])
        for cluster, location in (("dispatch", "us-west1"), ("grade-us-west1", "us-west1-b")):
            with self.subTest(cluster=cluster):
                self.assertIn(f"container clusters get-credentials {cluster} --location {location}"
                              " --project theorem-agent-infra", calls)
                self.assertEqual(self.entry(cluster), [f"gke_theorem-agent-infra_{location}_{cluster}",
                                                       "https://203.0.113.10", "stub-ca"])

    def test_a_context_at_the_old_address_moves_to_the_dns_endpoint_once(self) -> None:
        """A box installed before the move holds the manager at its public IP address in both
        its own file and the shared kubeconfig, and a merge behind the shared file would keep
        that address. The run after the move replaces both, and the run after that writes
        nothing for the cluster."""
        context = "gke_theorem-agent-infra_us-central1_theorem-multikueue"
        old = f"{context}\thttps://136.80.128.93\told-ca\n"
        (self.home / ".kube" / "config.d").mkdir(parents=True)
        (self.home / ".kube" / "config.d" / "theorem-multikueue").write_text(old)
        (self.home / ".kube" / "config").write_text(old)
        self.run_installer()
        moved = f"{context}\thttps://theorem-multikueue-fixture.gke.goog\t"
        self.assertEqual(self.entry("theorem-multikueue"), moved.split("\t"))
        self.assertIn(moved, (self.home / ".kube" / "config").read_text().splitlines())
        (self.log / "gcloud.argv").unlink()
        again = self.run_installer()
        self.assertEqual([call for call in again if "get-credentials theorem-multikueue" in call], [])


if __name__ == "__main__":
    unittest.main()
