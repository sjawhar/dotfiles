#!/usr/bin/env python3
"""installers/gcloud-sdk.sh turns gcloud's file logging off in the SDK it installs and in each
configuration of the configuration directory, and writes the kube contexts of the work clusters the
private overlay names.

gcloud copies a command's output into a log file under its configuration directory's logs/, so a
token it prints lands on disk. docker-credential-gcloud runs the SDK's own gcloud by path, past
shims/gcloud, so the installer sets the installation property, which every caller of the SDK reads
whatever its environment. A Google VM's snap gcloud reads no property of this SDK, so the installer
also sets the property in each named configuration, which every gcloud reading that directory reads.

Technique: the real installer against a stand-in SDK under a scratch HOME. The stand-in gcloud logs
its argv, answers `version` with the installer's pinned version (so nothing is downloaded), writes
the property line a `--configuration <name> config set` asks for and the kubeconfig
`get-credentials` asks for; a stand-in kubectl logs its argv and answers the context reads. The
metadata host is a closed port, so the Google VM branch (sudo) never runs. The work clusters come
from an overlay env.sh under a scratch DOTFILES_DIR, with neutral names.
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

PROJECT = "example-project"
OVERLAY_ENV = (
    "# the work clusters\n"
    f"KUBE_PROJECT={PROJECT}\n"
    'KUBE_CLUSTERS="alpha us-west1;beta us-west1-b beta.config;gamma us-central1;manager us-central1"\n'
    f"KUBE_DEFAULT_CONTEXT=gke_{PROJECT}_us-west1_alpha\n"
    'KUBE_DNS_CLUSTERS="gamma manager"\n'
)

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
            "DOTFILES_DIR": str(root / "dotfiles"),
        }
        self.overlay_env = root / "dotfiles" / ".secrets" / "dotfiles" / "env.sh"
        self.overlay_env.parent.mkdir(parents=True)
        self.overlay_env.write_text(OVERLAY_ENV)

    def run_raw(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(INSTALLER)], env=self.env, capture_output=True, text=True,
                              timeout=120, check=False)

    def run_installer(self) -> list[str]:
        result = self.run_raw()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return (self.log / "gcloud.argv").read_text().splitlines()

    def test_the_installation_turns_file_logging_off_before_any_other_gcloud_command(self) -> None:
        for run in ("first", "again"):
            with self.subTest(run=run):
                (self.log / "gcloud.argv").unlink(missing_ok=True)
                calls = self.run_installer()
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
                (self.log / "gcloud.argv").unlink()
                again = self.run_installer()
                self.assertEqual([call for call in again if call.startswith("--configuration ")], [])

    def test_the_manager_gets_a_context_and_the_overlays_default_context_is_current(self) -> None:
        """Every cluster of KUBE_CLUSTERS gets a context, the manager included. A kubeconfig with no
        current context gets KUBE_DEFAULT_CONTEXT, which is not the manager's: a manager runs no pod,
        so a bare read of a Job's pods there would find none."""
        self.env["STUB_CONTEXT"] = ""
        calls = self.run_installer()
        self.assertIn("container clusters get-credentials manager --location us-central1"
                      f" --project {PROJECT} --dns-endpoint", calls)
        self.assertTrue((self.home / ".kube" / "config.d" / "manager").is_file())
        kubectl = (self.log / "kubectl.argv").read_text().splitlines()
        self.assertIn(f"config use-context gke_{PROJECT}_us-west1_alpha", kubectl)

    def entry(self, cluster: str) -> list[str]:
        line = (self.home / ".kube" / "config.d" / cluster).read_text().rstrip("\n")
        return line.split("\t")

    def test_the_clusters_of_kube_dns_clusters_name_their_dns_endpoints(self) -> None:
        """A cluster of KUBE_DNS_CLUSTERS gets a context that names its DNS endpoint, which serves a
        certificate a public root signs and so carries no cluster CA. The others keep the address
        and the CA they have. An entry's third word is a second kubeconfig under ~/.kube."""
        calls = self.run_installer()
        for cluster, location in (("manager", "us-central1"), ("gamma", "us-central1")):
            with self.subTest(cluster=cluster):
                self.assertIn(f"container clusters get-credentials {cluster} --location {location}"
                              f" --project {PROJECT} --dns-endpoint", calls)
                self.assertEqual(self.entry(cluster), [f"gke_{PROJECT}_{location}_{cluster}",
                                                       f"https://{cluster}-fixture.gke.goog", ""])
        for cluster, location in (("alpha", "us-west1"), ("beta", "us-west1-b")):
            with self.subTest(cluster=cluster):
                self.assertIn(f"container clusters get-credentials {cluster} --location {location}"
                              f" --project {PROJECT}", calls)
                self.assertEqual(self.entry(cluster), [f"gke_{PROJECT}_{location}_{cluster}",
                                                       "https://203.0.113.10", "stub-ca"])
        self.assertTrue((self.home / ".kube" / "beta.config").is_file())

    def test_a_context_at_the_old_address_moves_to_the_dns_endpoint_once(self) -> None:
        """A machine installed before a cluster moved to its DNS endpoint holds it at its public IP
        address in both its own file and the shared kubeconfig, and a merge behind the shared file
        would keep that address. The run after the move replaces both, and the run after that
        writes nothing for the cluster."""
        context = f"gke_{PROJECT}_us-central1_manager"
        old = f"{context}\thttps://198.51.100.93\told-ca\n"
        (self.home / ".kube" / "config.d").mkdir(parents=True)
        (self.home / ".kube" / "config.d" / "manager").write_text(old)
        (self.home / ".kube" / "config").write_text(old)
        self.run_installer()
        moved = f"{context}\thttps://manager-fixture.gke.goog\t"
        self.assertEqual(self.entry("manager"), moved.split("\t"))
        self.assertIn(moved, (self.home / ".kube" / "config").read_text().splitlines())
        (self.log / "gcloud.argv").unlink()
        again = self.run_installer()
        self.assertEqual([call for call in again if "get-credentials manager" in call], [])

    def assert_no_context_and_one_sentence(self, result: subprocess.CompletedProcess[str], names: str) -> None:
        """The installer exited 0, so devbox/install.sh (set -e) goes on to its later steps; the SDK
        steps ran; no cluster was asked for credentials and no kubeconfig was written; and one line
        says which names the overlay lacks and where it comes from."""
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.log / "gcloud.argv").read_text().splitlines()
        self.assertIn("config set --installation core/disable_file_logging true", calls)
        self.assertTrue([call for call in calls if call.startswith("auth configure-docker ")], calls)
        self.assertTrue((self.home / ".local" / "bin" / "docker-credential-gcloud").is_symlink())
        self.assertIn("gcloud-sdk: docker credHelpers now route", result.stdout)
        self.assertEqual([call for call in calls if "get-credentials" in call], [])
        self.assertFalse((self.home / ".kube" / "config.d").exists())
        self.assertFalse((self.home / ".kube" / "config").exists())
        kubectl = self.log / "kubectl.argv"
        self.assertNotIn("use-context", kubectl.read_text() if kubectl.exists() else "")
        lines = [line for line in result.stderr.splitlines() if "comes from the private overlay at" in line]
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn(f"({names}) comes from the private overlay at {self.overlay_env.parent}", lines[0])

    def test_without_the_overlay_the_sdk_is_installed_no_context_is_written_and_it_exits_0(self) -> None:
        """No env.sh: the work kube contexts only add to the public install, so the installer does
        the SDK steps, says once where the cluster list comes from, and exits 0."""
        self.overlay_env.unlink()
        self.env["STUB_CONTEXT"] = ""
        self.assert_no_context_and_one_sentence(self.run_raw(),
                                                "KUBE_PROJECT,KUBE_CLUSTERS,KUBE_DEFAULT_CONTEXT,KUBE_DNS_CLUSTERS")

    def test_an_overlay_without_one_name_writes_no_context_names_it_and_exits_0(self) -> None:
        """An old overlay copy that lacks KUBE_DNS_CLUSTERS would write IP contexts for clusters
        that need the DNS endpoint, so a missing name stops the cluster step as a missing file does."""
        self.overlay_env.write_text("".join(line + "\n" for line in OVERLAY_ENV.splitlines()
                                            if not line.startswith("KUBE_DNS_CLUSTERS=")))
        self.env["STUB_CONTEXT"] = ""
        self.assert_no_context_and_one_sentence(self.run_raw(), "KUBE_DNS_CLUSTERS")

    def test_a_value_the_caller_exports_wins_over_the_overlay(self) -> None:
        self.env.update({"KUBE_PROJECT": "caller-project", "KUBE_CLUSTERS": "solo europe-west1",
                         "KUBE_DNS_CLUSTERS": "solo"})
        calls = self.run_installer()
        self.assertEqual([call for call in calls if "get-credentials" in call], [
            "container clusters get-credentials solo --location europe-west1 --project caller-project --dns-endpoint",
        ])


if __name__ == "__main__":
    unittest.main()
