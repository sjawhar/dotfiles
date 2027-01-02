#!/usr/bin/env python3
"""gh outside an agent session on a machine with no person's GitHub login gets the App's token.

On sami-devbox (dispatch://INFRA-993) a host shell's gh had no token. Where the machine's own git
config names `gh-app.host-profile` (installers/gh-app-host.sh), shims/gh mints an installation
token for the call's target owner with `gh-app-token <profile> --owner OWNER` and gives it to gh
as GH_TOKEN. gh-app-token and the real gh are stubs that record how they were called.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SHIMS = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bounded_launch import BoundedTestCase  # noqa: E402
from stdin_cases import SSH_CONNECTION, SSH_TTY, run_with_tty, run_without_tty  # noqa: E402
PROFILE = "[gh-app]\n\thost-profile = agent\n"


def executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


class HostToken(BoundedTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-host-token-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.calls = self.tmp / "calls"
        stubs, real = self.tmp / "stubs", self.tmp / "real"
        stubs.mkdir()
        real.mkdir()
        executable(stubs / "gh-app-token",
                   f'echo "gh-app-token $* life=$GH_APP_TOKEN_MIN_LIFETIME" >> "{self.calls}"\n'
                   'if [[ "$3" == upstream ]]; then echo ghp_PERSONAL; else echo "ghs_APP_$3"; fi')
        executable(real / "gh", f'echo "real gh $* token=${{GH_TOKEN:-none}}" >> "{self.calls}"')
        self.env = {
            "HOME": str(self.home), "LANG": "C.UTF-8", "TMPDIR": str(self.tmp),
            "PATH": os.pathsep.join([str(stubs), str(SHIMS), str(real), "/usr/bin", "/bin"]),
            "KNIVES_GH_BYPASS": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        }

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def machine_config(self, text: str = PROFILE) -> None:
        path = self.home / ".config" / "git" / "config"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def gh(self, *argv: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        return self.launch(["gh", *argv], env={**self.env, **env}, cwd=cwd or self.tmp, timeout=60)

    def recorded(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def git(self, *argv: str, cwd: Path | None = None) -> None:
        _ = subprocess.run(["/usr/bin/git", *argv], cwd=cwd, env=self.env, check=True, timeout=60)

    def checkout(self, name: str, *remotes: tuple[str, str]) -> Path:
        repo = self.tmp / name
        self.git("init", "-q", str(repo))
        for remote, url in remotes:
            self.git("-C", str(repo), "remote", "add", remote, url)
        return repo

    def assert_host_token(self, argv: tuple[str, ...], owner: str | None, env: dict[str, str],
                          cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        """The call passes, minting the App token of OWNER, or no token where OWNER is None."""
        self.calls.unlink(missing_ok=True)
        result = self.gh(*argv, cwd=cwd, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        if owner is None:
            self.assertIn("so no GitHub App installation token is minted", result.stderr)
            self.assertEqual(self.recorded(), [f"real gh {' '.join(argv)} token=none"])
        else:
            self.assertEqual(self.recorded(), [f"gh-app-token agent --owner {owner} life=1800",
                                               f"real gh {' '.join(argv)} token=ghs_APP_{owner}"])
        return result

    def test_api_repos_path_names_the_owner(self):
        self.machine_config()
        self.gh("api", "repos/theorem-labs/verification-skills", "--jq", ".full_name")
        self.assertEqual(self.recorded(), [
            "gh-app-token agent --owner theorem-labs life=1800",
            "real gh api repos/theorem-labs/verification-skills --jq .full_name token=ghs_APP_theorem-labs",
        ])

    def test_a_full_api_url_names_its_owner_as_knives_reads_it(self):
        """knives gh routes a gh api call by the owner after repos/, orgs/ or users/ of its endpoint, given alone or as
        a full https URL of GitHub's API hosts (api.github.com, uploads.github.com, in any case), whatever GH_REPO or
        the checkout say. It finds the endpoint past the flags and their values, and decodes an escaped letter, digit
        or -._~ in it. The host token now follows the same owner. Before, a full URL got the token of GH_REPO's owner,
        the checkout's or theorem-labs, a path gave way to GH_REPO, and a flag's value shaped like a path could name
        the owner. The controls name no owner, as knives reads them, so the call gets the owner of GH_REPO, the
        checkout or theorem-labs, as before: gh's {owner} placeholder (gh fills it from GH_REPO), a lone - as the
        endpoint, and a relative endpoint that starts with //. A full URL of another host is in
        test_an_api_endpoint_knives_mints_nothing_for_gets_no_token."""
        self.machine_config()
        repo = self.checkout("repo", ("origin", "https://github.com/METR/vivaria.git"))
        url = "https://api.github.com/repos/octocat/Hello-World"
        legion = {"GH_REPO": "sjawhar/legion"}
        for args, env, cwd, owner in (
            ((url,), {}, None, "octocat"),
            ((url,), legion, None, "octocat"),
            ((url,), {}, repo, "octocat"),
            (("HTTPS://API.GitHub.com/orgs/octocat/repos?per_page=100",), legion, None, "octocat"),
            (("https://uploads.github.com/repos/octocat/Hello-World/releases/1/assets",), {}, None, "octocat"),
            (("https://api.github.com//repos/octocat/Hello-World",), legion, None, "octocat"),
            (("https://api.github.com/%72epos/octocat/Hello-World",), legion, None, "octocat"),
            (("repos/%6Fctocat/Hello-World",), legion, None, "octocat"),
            (("repos/octocat/Hello-World",), legion, None, "octocat"),
            (("users/octocat",), {}, repo, "octocat"),
            (("--template", "repos/decoy/x", "repos/octocat/Hello-World"), legion, None, "octocat"),
            (("-it", "repos/decoy/x", "repos/octocat/Hello-World"), legion, None, "octocat"),
            (("repos/{owner}/{repo}/pulls", "--template", "repos/decoy/x"), legion, None, "sjawhar"),
            (("-", "--template", "repos/decoy/x"), legion, None, "sjawhar"),
            (("//repos/octocat/Hello-World",), legion, None, "sjawhar"),
        ):
            with self.subTest(args=args, env=env, checkout=cwd is not None):
                self.assert_host_token(("api", *args), owner, env, cwd)

    def test_a_graphql_call_gets_the_token_of_the_owner_its_query_names(self):
        """knives gh routes a gh api graphql call by the leftmost repository(owner:) or organization(login:) in the
        query fields, outside strings and # comments, or by the field a $variable there names, and the host token now
        follows it. Before, such a call got the token of GH_REPO's owner. Where knives names no owner (a decoy in a
        --template value, in a comment or in a string, a binding after --, --input, an owner that is no login), the
        call keeps GH_REPO's owner."""
        self.machine_config()
        legion = {"GH_REPO": "sjawhar/legion"}
        _ = (self.tmp / "body.json").write_text("{}")
        _ = (self.tmp / "q.graphql").write_text('query{repository(owner:"octocat",name:"x"){id}}\n')
        var = 'query=query($owner:String!){repository(owner:$owner,name:"x"){id}}'
        in_string = 'query={search(query:\'repository(owner:"decoy")\'){x} repository(owner:"octocat"){id}}'
        for args, owner in (
            (("graphql", "-f", 'query=query{repository(owner:"octocat",name:"x"){id}}'), "octocat"),
            (("/graphql", "-f", 'query={organization(login:"octocat"){id}}'), "octocat"),
            (("gr%61phql", "-f", 'query={organization(login:"octocat"){id}}'), "octocat"),
            (("https://api.github.com/graphql", "-f", 'query={organization(login:"octocat"){id}}'), "octocat"),
            (("graphql", "-f", 'query=query{organization(login:"first"){id} repository(owner:"second",name:"x"){id}}'),
             "first"),
            (("graphql", "-f", "owner=octocat", "-f", var), "octocat"),
            (("graphql", "-F", "query=@q.graphql"), "octocat"),
            (("graphql", "-f", in_string), "octocat"),
            (("graphql", "-f", var, "--", "-f", "owner=octocat"), "sjawhar"),
            (("graphql", "--template", 'repository(owner:"decoy")', "-f", "query=query{viewer{login}}"), "sjawhar"),
            (("graphql", "-f", 'query={viewer{login}} # repository(owner:"decoy")'), "sjawhar"),
            (("graphql", "--input", "body.json", "-f", 'query=query{repository(owner:"octocat",name:"x"){id}}'),
             "sjawhar"),
            (("graphql", "-f", 'query={repository(owner:"ac me"){id}}'), "sjawhar"),
        ):
            with self.subTest(args=args):
                self.assert_host_token(("api", *args), owner, legion)

    def test_an_api_endpoint_knives_mints_nothing_for_gets_no_token(self):
        """knives mints no token for these endpoints, and no other source stands in, since a token of another owner
        is the wrong one: an owner that is no GitHub login (repos/acme:other/x, an escaped / in it, a placeholder other
        than {owner}, or café), and a full URL that is not https to one of GitHub's API hosts (a lookalike host, a
        port, plain http, which knives refuses). The host route does the same: gh runs on its own auth. Before, each got
        a token of GH_REPO's owner. The calls run under en_US.UTF-8, whose [A-Za-z] takes é for a letter, so the owner
        check holds only where the shim reads bytes as C does."""
        self.machine_config()
        for endpoint in ("repos/acme:other/widgets", "repos/a%2Fb/widgets", "repos/{repo}/x",
                         "https://api.github.com.example.test/repos/octocat/Hello-World",
                         "https://api.github.com:443/repos/octocat/Hello-World",
                         "http://api.github.com/repos/octocat/Hello-World", "HTTPS://API.GITHUB.COM/users/caf\u00e9"):
            with self.subTest(endpoint=endpoint):
                result = self.assert_host_token(("api", endpoint), None,
                                                {"GH_REPO": "sjawhar/legion", "LC_ALL": "en_US.UTF-8"})
                self.assertNotIn("setlocale", result.stderr)
                self.assertIn("knives mints no GitHub App token for this gh api endpoint", result.stderr)

    def test_a_call_gh_sends_to_another_host_gets_no_token(self):
        """gh sends GH_TOKEN to github.com and also to *.ghe.com, github.localhost and every subdomain of github.com
        (garage.github.com gets a call of its own), so the host route's github.com App token must not go with a call
        that gh sends elsewhere. No token where GH_HOST, gh api --hostname or the host of -R, --repo or GH_REPO is not
        github.com, nor where gh could pick by itself a host it sends GH_TOKEN to: a remote of the checkout, the one
        host in gh's hosts.yml or config.yml, or an api_host other than api.github.com. Before, each got a token of
        the owner the shim read (of owner acme.ghe.com, for -R acme.ghe.com/octocat/x; of octocat, for api_host
        garage.github.com). The controls name github.com, in any case, or a remote on a host that gh sends no GH_TOKEN
        to; GITHUB.COM/sjawhar/legion names owner sjawhar."""
        self.machine_config()
        ghe = self.checkout("ghe", ("origin", "git@acme.ghe.com:octocat/x.git"))
        mirror = self.checkout("mirror", ("origin", "https://github.com/METR/vivaria.git"),
                               ("gitlab", "https://gitlab.com/METR/vivaria.git"))
        rewritten = self.checkout("rewritten", ("origin", "https://fixture.example.test/octocat/x.git"))
        self.git("config", "url.https://GitHub.com/.insteadOf", "https://fixture.example.test/", cwd=rewritten)
        fork = self.checkout("fork", ("origin", "https://github.com/decoy/x"),
                             ("upstream", "https://github.com/octocat/x"))
        default_repo = self.checkout("default-repo", ("origin", "https://github.com/decoy/x"))
        self.git("config", "remote.origin.gh-resolved", "octocat/x", cwd=default_repo)
        alias = self.checkout("ssh-alias", ("origin", "git@fixture-tenant:octocat/x.git"))
        dotcom_ssh = self.checkout("ssh-github", ("origin", "git@GitHub.com:octocat/x.git"))
        garage = self.checkout("garage", ("origin", "https://garage.github.com/octocat/x.git"))
        ssh_calls = self.tmp / "ssh-calls"
        executable(self.tmp / "stubs" / "ssh",
                   f'printf "%s\\n" "${{*: -1}}" >> "{ssh_calls}"\n'
                   '[[ "$1" == -G && "${*: -1}" == fixture-tenant ]] && echo "hostname acme.ghe.com"')
        hosts = self.home / ".config" / "gh" / "hosts.yml"
        hosts.parent.mkdir(parents=True)
        url = "repos/octocat/Hello-World"
        for argv, env, cwd, hosts_yml, owner in (
            (("api", url, "--hostname", "acme.ghe.com"), {}, None, "", None),
            (("api", "--hostname=github.localhost", url), {}, None, "", None),
            (("api", url), {"GH_HOST": "acme.ghe.com"}, None, "", None),
            (("api", url), {"GH_HOST": "garage.github.com"}, None, "", None),
            (("api", url), {"GH_HOST": "acme.ghe.com/.github.com"}, None, "", None),
            (("api", url, "--hostname=acme.ghe.com#.github.com"), {}, None, "", None),
            (("pr", "list", "-R", "acme.ghe.com/octocat/x"), {}, None, "", None),
            (("pr", "list", "--repo", "https://acme.ghe.com/octocat/x"), {}, None, "", None),
            (("pr", "list", "-R", "garage.github.com/octocat/x"), {}, None, "", None),
            (("pr", "list", "-R", "https://www.github.com/octocat/x"), {}, None, "", "octocat"),
            (("pr", "view", "https://WWW.github.com/octocat/x/pull/1"), {}, None, "", "octocat"),
            (("issue", "list"), {"GH_REPO": "acme.ghe.com/octocat/x"}, None, "", None),
            (("issue", "list"), {"GH_REPO": "garage.github.com/octocat/x"}, None, "", None),
            (("issue", "edit", "1", "--add-label", "-Rdecoy/x"),
             {"GH_REPO": "acme.ghe.com/octocat/x"}, None, "", None),
            (("issue", "edit", "--add-label", "--body", "https://acme.ghe.com/octocat/x/issues/1"),
             {"GH_REPO": "sjawhar/legion"}, None, "", None),
            (("issue", "list", "-R", "octocat/x"), {"GH_REPO": "acme.ghe.com/other/x"}, None, "", None),
            (("issue", "list", "-R", "octocat/x"), {"GH_REPO": "github.com/other/x"}, None, "", "octocat"),
            (("pr", "list"), {}, ghe, "", None),
            (("pr", "list"), {}, rewritten, "", "octocat"),
            (("api", "repos/{owner}/{repo}"), {}, fork, "", "octocat"),
            (("pr", "list"), {}, default_repo, "", "octocat"),
            (("issue", "list"), {}, default_repo, "", "octocat"),
            (("api", "repos/{owner}/{repo}"), {}, default_repo, "", "octocat"),
            (("repo", "view", "--json", "name"), {}, default_repo, "", "octocat"),
            (("pr", "list"), {}, alias, "github.com: {}\nacme.ghe.com: {}\n", None),
            (("pr", "list"), {}, dotcom_ssh, "", "octocat"),
            (("pr", "list"), {}, garage, "github.com: {}\ngarage.github.com: {}\n", None),
            (("api", url), {"GH_REPO": "sjawhar/legion"}, None, "garage.github.com:\n    user: octocat\n", None),
            (("api", url), {}, None, "github.com: {api_host: garage.github.com}\n", None),
            (("api", url), {}, None, "github.com: {api_host: api.github.com.}\n", None),
            (("api", url), {}, None, "github.com: {api_host: API.GitHub.com}\n", "octocat"),
            (("api", url), {}, None, "acme.ghe.com:\n    user: octocat\n", None),
            (("api", url), {}, None, "  acme.ghe.com: {user: alice}\n", None),
            (("api", url), {}, None, '"acme.gh\\x65.com": {user: alice}\n', None),
            (("api", url), {}, None, "{acme.ghe.com: {}, github.com: {}}\n", "octocat"),
            (("api", url), {}, None, "github.com: {api_host: mirror.example.test}\n", None),
            (("api", url), {}, None, "github.com: {api_host: api.github.com}\n", "octocat"),
            (("api", url, "--hostname", "github.com"), {}, None, "acme.ghe.com: {}\n", "octocat"),
            (("api", url, "--hostname", "API.GitHub.com"), {}, None, "", None),
            (("api", url, "--hostname", "GitHub.com"), {}, None, "", "octocat"),
            (("api", url), {"GH_HOST": "github.com"}, None, "", "octocat"),
            (("pr", "list", "-R", "GITHUB.COM/octocat/x"), {}, None, "", "octocat"),
            (("pr", "list", "-R=octocat/x"), {}, None, "", "octocat"),
            (("pr", "list", "-R", "https://github.com//%6Fctocat/x/"), {}, None, "", "octocat"),
            (("pr", "list", "-R", "https://github.com/octocat/x%2Fy"), {}, None, "", None),
            (("pr", "list", "-R", "acme.ghe.com/octocat/x", "--search", "-Rdecoy/x"), {}, None, "", None),
            (("pr", "list", "--search", "--", "-R", "octocat/x"), {}, None, "", "octocat"),
            (("workflow", "run", "build.yml", "--json", "-R", "acme.ghe.com/octocat/x"), {}, None, "", None),
            (("pr", "view", "https://acme.ghe.com/octocat/x/pull/1"), {}, None, "", None),
            (("repo", "view", "https://acme.ghe.com/octocat/x"), {}, None, "", None),
            (("repo", "view", "garage.github.com/octocat/x"), {}, None, "", None),
            (("repo", "create", "octocat/x", "--private"), {}, None, "", "octocat"),
            (("repo", "clone", "octocat/x", "projects/octocat/checkout"), {}, None, "", "octocat"),
            (("issue", "view", "https://garage.github.com/octocat/x/issues/1"), {}, None, "", None),
            (("issue", "view", "https://github.com/octocat/x/issues/1"), {}, None, "", "octocat"),
            (("--help=false", "auth", "status", "--hostname", "acme.ghe.com"), {}, None, "", None),
            (("api", "repos/{owner}/{repo}"), {"GH_REPO": "GITHUB.COM/sjawhar/legion"}, None, "", "sjawhar"),
            (("api", "repos/{owner}/{repo}"), {"GH_REPO": "https://github.com/%6Fctocat/x"}, None, "", "octocat"),
            (("api", "repos/{owner}/{repo}"), {"GH_REPO": "https://github.com//octocat/x/"}, None, "", "octocat"),
            (("pr", "list"), {}, mirror, "", "METR"),
            (("api", url), {}, None, "github.com:\n    user: x\nacme.ghe.com:\n    user: y\n", "octocat"),
        ):
            with self.subTest(argv=argv, env=env, checkout=cwd.name if cwd else None, hosts=hosts_yml):
                _ = hosts.write_text(hosts_yml)
                self.assert_host_token(argv, owner, env, cwd)
        self.assertEqual(ssh_calls.read_text().splitlines(), ["acme.ghe.com", "fixture-tenant"])
        _ = hosts.write_text("github.com: {user: bob}\n")
        _ = hosts.with_name("config.yml").write_text("hosts: {acme.ghe.com: {user: alice}}\n")
        self.assert_host_token(("api", url), None, {})
        _ = hosts.with_name("config.yml").write_text("hosts: {garage.github.com: {user: alice}}\n")
        self.assert_host_token(("api", url), None, {"GH_REPO": "sjawhar/legion"})

    def test_options_ahead_of_the_command_are_the_commands_own(self):
        """cobra finds the command past the options ahead of it and parses them as the command's own, so gh
        --help=false api repos/octocat/x calls octocat's API, and gh --hostname acme.ghe.com api … goes to
        acme.ghe.com. Before, the shim read neither as a gh api call: it took GH_REPO's owner, or a -R inside a
        --template value."""
        self.machine_config()
        legion = {"GH_REPO": "sjawhar/legion"}
        for argv, env, owner in (
            (("--help=false", "api", "repos/octocat/Hello-World"), legion, "octocat"),
            (("--help=false", "api", "user", "--template", "-Rdecoy/x"), legion, "sjawhar"),
            (("--hostname", "acme.ghe.com", "api", "repos/octocat/Hello-World"), legion, None),
        ):
            with self.subTest(argv=argv):
                self.assert_host_token(argv, owner, env)

    def test_flags_route_as_knives_reads_them(self):
        """The shim reads the value flags knives reads for each command (command_value_flags, SEARCH_VALUE_FLAGS,
        repo_value_flags), so a -R that is another flag's value names no repository: gh issue edit 1 --add-label
        -Rdecoy/x edits GH_REPO's issue with the label -Rdecoy/x, and gh repo edit, which takes no -R, edits the
        checkout's repository. As knives routes them, gh repo fork --org gets the organization's token, gh search the
        first owner of --owner (pflag reads it as CSV, and an empty value adds none) before -R and GH_REPO, and the
        first of several --repo. Before, each got the token of decoy, octocat, sjawhar or other/x's owner."""
        self.machine_config()
        octo = self.checkout("octo", ("origin", "https://github.com/octocat/x.git"))
        legion = {"GH_REPO": "sjawhar/legion"}
        for argv, env, cwd, owner in (
            (("issue", "edit", "1", "--add-label", "-Rdecoy/x"), legion, None, "sjawhar"),
            (("pr", "edit", "1", "--add-reviewer", "--repo=decoy/x"), legion, None, "sjawhar"),
            (("repo", "edit", "--add-topic", "-Rdecoy/x"), {}, octo, "octocat"),
            (("repo", "fork", "octocat/x", "--org", "other", "--clone=false"), {}, None, "other"),
            (("repo", "fork", "octocat/x", "--org=café"), {}, None, "octocat"),
            (("search", "repos", "--owner", "octocat", "--limit", "1", "--json", "name"), legion, None, "octocat"),
            (("search", "issues", "--owner=", "--owner=octocat", "bug"), legion, None, "octocat"),
            (("search", "issues", '--owner="octocat"', "bug"), legion, None, "octocat"),
            (("search", "issues", "--owner=octocat,another", "bug"), legion, None, "octocat"),
            (("search", "issues", "--label", "--owner", "acme"), legion, None, "sjawhar"),
            (("search", "issues", "--repo", "octocat/x", "--repo", "other/x"), {}, None, "octocat"),
            (("issue", "list", "--repo", "octocat/x", "--repo", "other/x"), {}, None, "other"),
        ):
            with self.subTest(argv=argv, env=env, checkout=cwd.name if cwd else None):
                self.assert_host_token(argv, owner, env, cwd)

    def test_repo_flags_name_the_owner(self):
        self.machine_config()
        for argv in (["pr", "list", "-R", "sjawhar/dotfiles"], ["pr", "list", "--repo=sjawhar/dotfiles"],
                     ["pr", "list", "-Rsjawhar/dotfiles"], ["pr", "list", "--repo", "github.com/sjawhar/dotfiles"]):
            self.calls.unlink(missing_ok=True)
            self.gh(*argv)
            self.assertEqual(self.recorded()[0], "gh-app-token agent --owner sjawhar life=1800", argv)

    def test_gh_repo_env_names_the_owner(self):
        self.machine_config()
        self.gh("issue", "list", GH_REPO="sjawhar/legion")
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner sjawhar life=1800")

    def test_origin_remote_names_the_owner(self):
        self.machine_config()
        repo = self.checkout("repo", ("origin", "https://github.com/METR/vivaria.git"))
        self.gh("pr", "list", cwd=repo)
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner METR life=1800")

    def test_no_target_defaults_to_theorem_labs(self):
        self.machine_config()
        self.gh("api", "user")
        self.assertEqual(self.recorded()[0], "gh-app-token agent --owner theorem-labs life=1800")

    def test_a_personal_fallback_token_is_not_used(self):
        self.machine_config()
        result = self.gh("api", "repos/upstream/x")
        self.assertIn("no GitHub App installation token for owner upstream", result.stderr)
        self.assertEqual(self.recorded()[1], "real gh api repos/upstream/x token=none")

    def test_a_caller_token_wins(self):
        self.machine_config()
        for var in ("GH_TOKEN", "GITHUB_TOKEN"):
            self.calls.unlink(missing_ok=True)
            self.gh("api", "user", **{var: "ghs_CALLER"})
            self.assertFalse(any(c.startswith("gh-app-token") for c in self.recorded()), var)

    def test_without_a_host_profile_nothing_is_minted(self):
        self.gh("api", "user")
        self.assertEqual(self.recorded(), ["real gh api user token=none"])

    def test_auth_verbs_reach_the_real_gh_unchanged(self):
        self.machine_config()
        self.gh("auth", "status")
        self.assertEqual(self.recorded(), ["real gh auth status token=none"])

    def test_a_call_over_ssh_takes_the_agent_route_and_mints_no_host_token(self):
        """An agent's gh has only a placeholder login, so with KNIVES_GH_BYPASS (this class's knives-free route) the
        agent route refuses the call before gh runs: the refusal is that route's, and no host token is minted."""
        self.machine_config()
        result = run_without_tty(["gh", "api", "repos/theorem-labs/x"],
                                 env={**self.env, "SSH_CONNECTION": SSH_CONNECTION,
                                      "DOTFILES_DIR": str(SHIMS.parent)},
                                 cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("gh shim: REFUSED: `gh api …`", result.stderr)
        self.assertIn("KNIVES_GH_BYPASS is set", result.stderr)
        self.assertEqual(self.recorded(), [])

    def test_a_persons_ssh_session_still_gets_the_host_token(self):
        self.machine_config()
        result = run_without_tty(["gh", "api", "repos/theorem-labs/x"],
                                 env={**self.env, "SSH_CONNECTION": SSH_CONNECTION, "SSH_TTY": SSH_TTY},
                                 cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.recorded()[-1], "real gh api repos/theorem-labs/x token=ghs_APP_theorem-labs")

    def test_gh_auth_status_in_a_persons_pane_with_no_ssh_tty_is_the_persons(self):
        self.machine_config()
        result = run_with_tty(["gh", "auth", "status"], env={**self.env, "SSH_CONNECTION": SSH_CONNECTION},
                              cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("non-interactive SSH", result.stderr)
        self.assertEqual(self.recorded(), ["real gh auth status token=none"])

    def test_a_persons_pane_with_no_ssh_tty_gets_the_host_token(self):
        self.machine_config()
        result = run_with_tty(["gh", "api", "repos/theorem-labs/x"],
                              env={**self.env, "SSH_CONNECTION": SSH_CONNECTION}, cwd=self.tmp, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("non-interactive SSH", result.stderr)
        self.assertEqual(self.recorded()[-1], "real gh api repos/theorem-labs/x token=ghs_APP_theorem-labs")


if __name__ == "__main__":
    unittest.main()
