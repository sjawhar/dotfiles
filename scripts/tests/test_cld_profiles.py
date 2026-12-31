#!/usr/bin/env python3
"""scripts/cld --profile: the config dir claude runs under, what a profile links, and the model route."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
CLD = DOTFILES / "scripts" / "cld"

TRACKED = tuple(
    line.strip()[len("!.claude/"):]
    for line in (DOTFILES / ".gitignore").read_text(encoding="utf-8").splitlines()
    if line.strip().startswith("!.claude/")
)
SHARED = (*TRACKED, "plugins/")
PER_ACCOUNT = (".claude.json", ".credentials.json", "policy-limits.json", "remote-settings.json", "projects/")
STUB = """#!/bin/bash
echo "CONFIG=${CLAUDE_CONFIG_DIR:-unset}"
echo "ARGS=$*"
settings=unset
while (($#)); do [[ $1 == --settings ]] && settings=$2; shift; done
echo "SETTINGS=$settings"
echo "ENVOY=${ENVOY_URL-unset} ${ENVOY_NATS_URL-unset} ${NATS_NKEY_SEED_FILE-unset}"
route=$(python3 - "$settings" <<'PY'
import json, os, sys
env = dict(os.environ)
try:
    with open(sys.argv[1], encoding="utf-8") as settings:
        env.update(json.load(settings).get("env", {}))
except (OSError, ValueError, AttributeError):
    pass
print(env.get("AGENT_SECRETS_MACHINE_IDENTITY", "unset"), env.get("AGENT_SECRETS_MACHINE_AUDIENCE", "unset"))
PY
)
echo "ROUTE=$route"
"""


class CldProfiles(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.dotfiles = root / "dotfiles"
        self.dotfiles.mkdir()
        (self.dotfiles / "scripts").symlink_to(DOTFILES / "scripts")
        self.canonical = self.dotfiles / ".claude"
        self.canonical.mkdir()
        for name in SHARED + PER_ACCOUNT:
            if name.endswith("/"):
                (self.canonical / name).mkdir()
            else:
                (self.canonical / name).write_text("{}", encoding="utf-8")
        home = root / "home"
        (home / ".config").mkdir(parents=True)
        stubs = root / "bin"
        stubs.mkdir()
        claude = stubs / "claude"
        claude.write_text(STUB, encoding="utf-8")
        claude.chmod(claude.stat().st_mode | stat.S_IEXEC)
        self.root = root
        self.env = {
            "DOTFILES_DIR": str(self.dotfiles),
            "HOME": str(home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(home / ".config"),
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def cld(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CLD), *args],
            capture_output=True,
            text=True,
            env={**self.env, **extra},
            check=False,
            timeout=60,
        )

    def fields(self, result: subprocess.CompletedProcess[str]) -> dict[str, str]:
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def launched(self, result: subprocess.CompletedProcess[str]) -> tuple[str, str]:
        fields = self.fields(result)
        return fields["CONFIG"], fields["ARGS"]

    def test_default_profile_keeps_its_own_login_without_cld_settings(self) -> None:
        for args in ((), ("--profile", "default")):
            with self.subTest(args=args):
                fields = self.fields(self.cld(*args, "-p", "hi"))
                self.assertEqual(fields["SETTINGS"], "unset")
                self.assertTrue(fields["ARGS"].endswith("-p hi"), fields["ARGS"])

    def test_a_profiles_cld_settings_is_its_model_route(self) -> None:
        """A profile's own settings file supplies its model route."""
        for name, args in (("default", ()), ("theorem", ("--profile", "theorem")), ("trajectory", ("--profile", "trajectory"))):
            directory = self.canonical if name == "default" else self.dotfiles / ".claude-profiles" / name
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "cld-settings.json").write_text('{"apiKeyHelper": "x"}', encoding="utf-8")
            with self.subTest(name):
                self.assertEqual(self.fields(self.cld(*args))["SETTINGS"], str(directory / "cld-settings.json"))

    def with_env_local(self, identity: str, audience: str) -> None:
        """This machine's env.local names a route, as box-identity/move's switch leaves it."""
        (self.dotfiles / "agent-secrets").symlink_to(DOTFILES / "agent-secrets")
        env_local = Path(self.env["HOME"]) / ".config" / "agent-secrets" / "env.local"
        env_local.parent.mkdir(parents=True)
        env_local.write_text(
            f"AGENT_SECRETS_MACHINE_IDENTITY={identity}\nAGENT_SECRETS_MACHINE_AUDIENCE={audience}\n",
            encoding="utf-8")

    def test_a_session_takes_the_route_of_env_local(self) -> None:
        """With no route in its environment, a cld session runs with env.local's route, which
        scripts/agent-session reads for every launcher."""
        self.with_env_local("metadata", "https://broker.example/box-a")
        self.assertEqual(self.fields(self.cld())["ROUTE"], "metadata https://broker.example/box-a")

    def test_a_route_an_earlier_box_move_wrote_into_cld_settings_loses_to_env_local(self) -> None:
        """A box move once wrote the route into cld-settings.json's env map, and Claude Code applies
        that map over the environment: a stale entry there would send the session as the old
        machine. cld takes the three route names out of the file before claude starts, and keeps
        every other byte of meaning in it, and its mode."""
        self.with_env_local("metadata", "https://broker.example/box-b")
        settings = self.canonical / "cld-settings.json"
        settings.write_text(json.dumps({
            "apiKeyHelper": "secrets get --value KEY",
            "env": {"AGENT_SECRETS_URL": "https://old.example", "AGENT_SECRETS_MACHINE_IDENTITY": "metadata",
                    "AGENT_SECRETS_MACHINE_AUDIENCE": "https://broker.example/box-a", "KEEP": "1"},
        }), encoding="utf-8")
        settings.chmod(0o600)
        fields = self.fields(self.cld())
        self.assertEqual(fields["ROUTE"], "metadata https://broker.example/box-b")
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")),
                         {"apiKeyHelper": "secrets get --value KEY", "env": {"KEEP": "1"}})
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
        self.assertEqual(fields["SETTINGS"], str(settings))

    def test_a_cld_settings_without_route_names_or_that_cld_cannot_read_is_left_as_it_is(self) -> None:
        settings = self.canonical / "cld-settings.json"
        for name, text in (("no route names", '{"apiKeyHelper": "x",  "env": {"KEEP": "1"}}\n'),
                           ("not JSON", '{"apiKeyHelper": \n'),
                           ("env is not a map", '{"env": ["AGENT_SECRETS_URL"]}\n')):
            with self.subTest(name):
                settings.write_text(text, encoding="utf-8")
                before = settings.stat().st_mtime_ns
                self.assertEqual(self.fields(self.cld())["SETTINGS"], str(settings))
                self.assertEqual(settings.read_text(encoding="utf-8"), text)
                self.assertEqual(settings.stat().st_mtime_ns, before)

    def test_trajectory_profile_keeps_its_own_login_without_cld_settings(self) -> None:
        trajectory = str(self.dotfiles / ".claude-profiles" / "trajectory")
        for name, args, extra in (("flag", ("--profile", "trajectory"), {}), ("inherited", (), {"CLAUDE_CONFIG_DIR": trajectory})):
            with self.subTest(name):
                fields = self.fields(self.cld(*args, "-p", "hi", **extra))
                self.assertEqual(fields["CONFIG"], trajectory)
                self.assertEqual(fields["SETTINGS"], "unset")
                self.assertTrue(fields["ARGS"].endswith("-p hi"), fields["ARGS"])

    def test_named_profile_keeps_its_own_login(self) -> None:
        self.assertEqual(self.fields(self.cld("--profile", "theorem"))["SETTINGS"], "unset")

    def test_no_profile_gets_an_envoy_variable(self) -> None:
        """The claude-envoy bridge reads Dispatch and Envoy from the profile's envoy.json, and each
        of these variables overrides its field there: one cld exported would turn Envoy on for a
        named profile that has no envoy.json. A fresh NATS seed cache sits where
        scripts/envoy-nats-seed finds it, so a cld that still asked that script would export
        NATS_NKEY_SEED_FILE."""
        runtime = self.root / "run"
        (runtime / "envoy").mkdir(parents=True, mode=0o700)
        seed = runtime / "envoy" / "nats-nkey-seed-omp-session"
        seed.write_text("SU" + "A" * 56, encoding="utf-8")
        seed.chmod(0o600)
        for name, args in (("default profile", ()), ("named profile", ("--profile", "theorem"))):
            with self.subTest(name):
                fields = self.fields(self.cld(*args, XDG_RUNTIME_DIR=str(runtime)))
                self.assertEqual(fields["ENVOY"], "unset unset unset")

    def test_profile_runs_claude_in_its_own_dir_without_the_flag(self) -> None:
        profile = self.dotfiles / ".claude-profiles" / "theorem"
        for flag in (["--profile", "theorem"], ["--profile=theorem"]):
            with self.subTest(flag=flag):
                config, args = self.launched(self.cld("--resume", "abc", *flag, "-p", "hi"))
                self.assertEqual(config, str(profile))
                self.assertTrue(args.endswith("--resume abc -p hi"), args)
                self.assertNotIn("--profile", args)
                self.assertNotIn("theorem", args)

    def test_profile_shares_configuration_but_not_login_or_org_state(self) -> None:
        profile = self.dotfiles / ".claude-profiles" / "theorem"
        self.launched(self.cld("--profile", "theorem"))
        self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o700)
        for name in SHARED:
            with self.subTest(shared=name):
                self.assertEqual(os.readlink(profile / name), str(self.canonical / name))
        for name in PER_ACCOUNT:
            with self.subTest(per_account=name):
                self.assertFalse((profile / name).exists() or (profile / name).is_symlink())

    def test_entries_already_in_a_profile_are_left_alone(self) -> None:
        profile = self.dotfiles / ".claude-profiles" / "own"
        profile.mkdir(parents=True)
        (profile / "CLAUDE.md").write_text("the profile's own", encoding="utf-8")
        self.launched(self.cld("--profile", "own"))
        self.assertFalse((profile / "CLAUDE.md").is_symlink())
        self.assertEqual((profile / "CLAUDE.md").read_text(encoding="utf-8"), "the profile's own")
        self.assertEqual(os.readlink(profile / "settings.json"), str(self.canonical / "settings.json"))

    def test_a_profile_links_the_canonical_rules_dir_only_when_there_is_one(self) -> None:
        """A named profile links the canonical config dir's rules/ like its other shared entries, and
        links none while the canonical dir has none."""
        profile = self.dotfiles / ".claude-profiles" / "named"
        _ = self.launched(self.cld("--profile", "named"))
        self.assertFalse(os.path.lexists(profile / "rules"))
        (self.canonical / "rules").mkdir()
        _ = self.launched(self.cld("--profile", "named"))
        self.assertEqual(os.readlink(profile / "rules"), str(self.canonical / "rules"))

    def path_without(self, *names: str) -> str:
        """A PATH of this test's stubs and every command in /usr/bin and /bin but NAMES."""
        tools = self.root / f"tools-without-{'-'.join(names)}"
        tools.mkdir()
        for directory in ("/usr/bin", "/bin"):
            for entry in os.scandir(directory):
                if entry.name not in names and not os.path.lexists(tools / entry.name):
                    (tools / entry.name).symlink_to(entry.path)
        path = f"{self.root / 'bin'}:{tools}"
        for name in names:
            self.assertIsNone(shutil.which(name, path=path), name)
        self.assertIsNotNone(shutil.which("bash", path=path))
        return path

    def test_a_named_profile_starts_without_python3(self) -> None:
        """Linking needs no python3. (This profile has no cld-settings.json, whose clean-up uses it.)"""
        (self.canonical / "rules").mkdir()
        profile = self.dotfiles / ".claude-profiles" / "named"
        config, _ = self.launched(self.cld("--profile", "named", PATH=self.path_without("python3")))
        self.assertEqual(config, str(profile))
        for name in (*SHARED, "rules"):
            with self.subTest(shared=name):
                self.assertEqual(os.readlink(profile / name), str(self.canonical / name))

    def test_a_link_that_cannot_be_made_stops_the_launch(self) -> None:
        """ln's own message says why."""
        if os.geteuid() == 0:
            self.skipTest("root ignores the directory's mode")
        (self.canonical / "rules").mkdir()
        profile = self.dotfiles / ".claude-profiles" / "named"
        profile.mkdir(parents=True, mode=0o700)
        profile.chmod(0o500)
        try:
            result = self.cld("--profile", "named")
        finally:
            profile.chmod(0o700)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Permission denied", result.stderr)
        self.assertNotIn("CONFIG=", result.stdout)

    def test_flag_beats_inherited_dir_which_beats_the_canonical_one(self) -> None:
        inherited = str(self.dotfiles / ".claude-profiles" / "parent")
        cases = [
            ((), {}, str(self.canonical)),
            ((), {"CLAUDE_CONFIG_DIR": inherited}, inherited),
            (("--profile", "default"), {"CLAUDE_CONFIG_DIR": inherited}, str(self.canonical)),
            (("--profile", "theorem"), {"CLAUDE_CONFIG_DIR": inherited}, str(self.dotfiles / ".claude-profiles" / "theorem")),
        ]
        for args, extra, expected in cases:
            with self.subTest(args=args, env=extra):
                config, _ = self.launched(self.cld(*args, **extra))
                self.assertEqual(config, expected)

    def test_inherited_named_profile_gets_no_gateway_route(self) -> None:
        inherited = str(self.dotfiles / ".claude-profiles" / "parent")
        self.assertEqual(self.fields(self.cld(CLAUDE_CONFIG_DIR=inherited))["SETTINGS"], "unset")

    def test_bad_profile_names_refuse_before_claude_runs(self) -> None:
        for args in (("--profile", ".."), ("--profile", ".hidden"), ("--profile", "a/b"), ("--profile",)):
            with self.subTest(args=args):
                result = self.cld(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("CONFIG=", result.stdout)
                self.assertIn("cld:", result.stderr)
        self.assertFalse((self.dotfiles / ".claude-profiles").exists())


if __name__ == "__main__":
    unittest.main()
