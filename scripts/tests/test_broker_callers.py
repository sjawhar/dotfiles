#!/usr/bin/env python3
"""The gws tier commands (gws/accounts.json), the mailbox credential commands (mailbox.toml) and the
Retell MCP server (omp/mcp.personal.json) that ask the secrets broker run its client, agent-secrets, after
agent-secrets/broker-url.sh.

The client exits 2 ("AGENT_SECRETS_URL is required") when the process has no broker URL. On a
machine without the helper scripts/agent-secrets-session starts omp before it loads broker-url.sh, so
an omp started with no URL gives none to an MCP server it starts or to its eval kernel, which passes
on only the URL omp has (omp/config.yml's eval.envPassthrough). So each command runs here with no
AGENT_SECRETS_* variable, a fresh HOME and a recording client first on PATH, and the client must get
broker.env's URL, the secret name first, and the command's own reason, never the placeholder "no reason given"
that a deleted wrapper wrote in a caller's place. Two planted commands, one without the loader and
one with the placeholder, show that each check fails on the defect it is for.

Each command must also hand its program the variable that program reads, and each key of the
personal account must be one this repository's store holds, because that store is the source of the
broker's copy: secrets.env for a key given at once (agent tier, no --wait), secrets.human.d for a
key a person approves (human tier, --wait). Mailbox's scrub_env_patterns must cover each name and
variable its credential commands use, so no credential reaches another command's child. Planted
commands show that these checks fail too.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
COMMITTED_URL = (DOTFILES / "agent-secrets" / "broker.env").read_text().split("AGENT_SECRETS_URL=", 1)[1].split()[0]
PLACEHOLDER = "no reason given"

# The recording client: one argument per line, then the broker URL it was given. It runs nothing.
CLIENT = r"""#!/bin/sh
for arg do printf '%s\n' "$arg"; done > "$CLIENT_LOG"
printf '%s\n' "${AGENT_SECRETS_URL:-}" > "$CLIENT_LOG.url"
"""


def stored_keys() -> dict[str, set[str]]:
    """The key names of each tier of the store, never their values: agent (secrets.env), human (secrets.human.d)."""
    tiers = {"agent": [DOTFILES / "secrets.env"], "human": sorted((DOTFILES / "secrets.human.d").glob("*.env"))}
    key = re.compile(r"([A-Z][A-Z0-9_]*)=")
    return {tier: {m.group(1) for f in files for line in f.read_text().splitlines() if (m := key.match(line))} for tier, files in tiers.items()}


def requested(command: list[str]) -> list[tuple[str, str]]:
    """(name, variable) for each secret the client is asked for, NAME or NAME=VARIABLE before its flags."""
    found = []
    for arg in command[command.index("agent-secrets") + 1 :]:
        if arg.startswith("-"):
            break
        name, eq, variable = arg.partition("=")
        found.append((name, variable if eq else name))
    return found


def gws_variable(account: str, tier: str) -> str:
    """The variable gws-accounts reads a tier's credential from: GWS_<ACCOUNT>_<TIER>_OAUTH, each name
    upper-cased with every character outside A-Z0-9 turned into _ (gws-accounts README)."""
    return "GWS_" + "_".join(re.sub(r"[^A-Z0-9]", "_", part.upper()) for part in (account, tier)) + "_OAUTH"


def variable_problems(label: str, command: list[str]) -> list[str]:
    """Where the variable the client fills is not the one gws or mailbox reads."""
    kind, account, what = label.split(" ", 2)
    if kind == "gws":
        wanted = gws_variable(account, what)
    elif kind == "mailbox":
        wanted = command[command.index("--env") + 1]
    else:
        return []
    filled = [variable for _, variable in requested(command)]
    return [] if filled == [wanted] else [f"{label} fills {filled}, but its program reads {wanted}"]


def store_problems(label: str, command: list[str], stored: dict[str, set[str]]) -> list[str]:
    """Where a command of the personal account asks for a key its tier's store does not hold."""
    if label.split(" ", 2)[1] != "personal":
        return []
    tier, store = ("human", "secrets.human.d") if "--wait" in command else ("agent", "secrets.env")
    return [f"{label} asks for {name}, which {store} lacks" for name, _ in requested(command) if name not in stored[tier]]


def scrub_problems(patterns: list[str], commands: dict[str, list[str]]) -> list[str]:
    """Each name and variable a mailbox credential command uses that no scrub pattern matches."""
    used = {word for label, command in commands.items() if label.startswith("mailbox ") for pair in requested(command) for word in pair}
    return [f"no scrub_env_patterns entry matches {word}" for word in sorted(used) if not any(fnmatch.fnmatchcase(word, p) for p in patterns)]


def broker_commands() -> dict[str, list[str]]:
    """Every gws tier command, mailbox credential command and omp MCP server that names agent-secrets."""
    commands: dict[str, list[str]] = {}
    for account, entry in json.loads((DOTFILES / "gws" / "accounts.json").read_text()).items():
        for tier, value in entry.get("tiers", {}).items():
            if "agent-secrets" in " ".join(value["command"]):
                commands[f"gws {account} {tier}"] = list(value["command"])
    mailbox = tomllib.loads((DOTFILES / "mailbox.toml").read_text())
    for account, entry in mailbox.get("accounts", {}).items():
        for key, value in entry.items():
            if key.endswith("_credential_cmd") and "agent-secrets" in " ".join(value):
                commands[f"mailbox {account} {key}"] = list(value)
    for name, server in json.loads((DOTFILES / "omp" / "mcp.personal.json").read_text())["mcpServers"].items():
        argv = [server.get("command", ""), *server.get("args", [])]
        if "agent-secrets" in " ".join(argv):
            commands[f"omp mcp {name}"] = argv
    return commands


def omp_expand(value: str, environment: dict[str, str]) -> str:
    """omp's expansion of ${VAR} and ${VAR:-default} in an MCP server's config before it starts the
    server (oh-my-pi packages/coding-agent/src/discovery/helpers.ts, expandEnvVars)."""

    def one(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        found = environment.get(name)
        if found is not None and (default is None or found != ""):
            return found
        return default if default is not None else match.group(0)

    return re.sub(r"\$\{([^}:]+)(?::-([^}]*))?\}", one, value)


def problems(command: list[str], dotfiles_dir_set: bool = True) -> list[str]:
    """What the client did not get when command ran with no broker URL in its environment. Without
    DOTFILES_DIR, the dotfiles are found at $HOME/.dotfiles, as on a machine that installed them."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        (root / "home").mkdir()
        client = root / "bin" / "agent-secrets"
        client.write_text(CLIENT)
        client.chmod(0o755)
        log = root / "client.log"
        environment = {"PATH": f"{root / 'bin'}:/usr/bin:/bin", "HOME": str(root / "home"), "CLIENT_LOG": str(log)}
        if dotfiles_dir_set:
            environment["DOTFILES_DIR"] = str(DOTFILES)
        else:
            (root / "home" / ".dotfiles").symlink_to(DOTFILES)
        # gws appends its own path and arguments to a tier command; a command that already
        # names its own command after `--` gets nothing more.
        argv = command + (["gws-stand-in"] if command[-1] == "--" else [])
        result = subprocess.run(argv, env=environment, capture_output=True, text=True, timeout=30)
        if result.returncode != 0 or not log.exists():
            return [f"exit {result.returncode}, client not run: {result.stderr.strip()}"]
        found = []
        url = Path(f"{log}.url").read_text().strip()
        if url != COMMITTED_URL:
            found.append(f"the client got AGENT_SECRETS_URL {url!r}, not broker.env's {COMMITTED_URL!r}")
        args = log.read_text().splitlines()
        if not args or args[0].startswith("-"):
            found.append(f"no secret name before the flags: {args}")
        reason = args[args.index("--reason") + 1] if "--reason" in args[:-1] else ""
        if not reason.strip() or reason.lower().startswith(PLACEHOLDER):
            found.append(f"the reason is {reason!r}")
        return found


class BrokerCallersTest(unittest.TestCase):
    def test_there_are_commands_to_check(self) -> None:
        # Eight gws tiers, six mailbox commands and the Retell MCP server ask the broker today; an
        # empty set would pass every row below with nothing checked.
        self.assertEqual(len(broker_commands()), 15, sorted(broker_commands()))

    def test_each_command_gives_the_client_the_url_its_name_and_its_own_reason(self) -> None:
        for name, command in broker_commands().items():
            for dotfiles_dir_set in (True, False):
                with self.subTest(command=name, dotfiles_dir_set=dotfiles_dir_set):
                    self.assertEqual(problems(command, dotfiles_dir_set), [])

    def test_the_retell_server_survives_omp_s_expansion_of_its_arguments(self) -> None:
        retell = broker_commands()["omp mcp retell"]
        for environment in ({"DOTFILES_DIR": str(DOTFILES)}, {}):
            with self.subTest(dotfiles_dir_set=bool(environment)):
                expanded = [omp_expand(arg, environment) for arg in retell]
                self.assertEqual(problems(expanded, dotfiles_dir_set=bool(environment)), [])

    def test_a_command_without_the_loader_is_caught(self) -> None:
        planted = ["agent-secrets", "GWS_EXAMPLE_OAUTH", "--reason", "gws example", "--"]
        self.assertTrue(any("AGENT_SECRETS_URL" in problem for problem in problems(planted)))

    def test_a_command_with_the_placeholder_reason_is_caught(self) -> None:
        command = next(iter(broker_commands().values()))
        planted = [PLACEHOLDER + " | session: x" if arg == command[command.index("--reason") + 1] else arg for arg in command]
        self.assertTrue(any("the reason is" in problem for problem in problems(planted)))

    def test_each_command_fills_the_variable_its_program_reads(self) -> None:
        for name, command in broker_commands().items():
            with self.subTest(command=name):
                self.assertEqual(variable_problems(name, command), [])

    def test_each_personal_command_asks_for_a_key_the_store_holds(self) -> None:
        stored = stored_keys()
        personal = {name: command for name, command in broker_commands().items() if name.split(" ", 2)[1] == "personal"}
        self.assertEqual(len(personal), 7, sorted(personal))
        for name, command in personal.items():
            with self.subTest(command=name):
                self.assertEqual(store_problems(name, command, stored), [])

    def test_a_renamed_key_without_its_variable_is_caught(self) -> None:
        command = broker_commands()["gws personal read"]
        name = requested(command)[0][0]
        planted = ["EXAMPLE_" + name if arg.split("=", 1)[0] == name else arg for arg in command]
        self.assertTrue(any("but its program reads" in problem for problem in variable_problems("gws personal read", planted)))

    def test_a_key_the_store_lacks_is_caught(self) -> None:
        command = broker_commands()["mailbox personal read_credential_cmd"]
        name, variable = requested(command)[0]
        planted = [f"EXAMPLE_{name}={variable}" if arg.split("=", 1)[0] == name else arg for arg in command]
        self.assertTrue(any("secrets.env lacks" in problem for problem in store_problems("mailbox personal read_credential_cmd", planted, stored_keys())))

    def test_a_human_key_asked_for_at_once_is_caught(self) -> None:
        # The modify key is in secrets.human.d; a command with no --wait asks for it at the agent tier.
        command = broker_commands()["gws personal modify"]
        wait = command.index("--wait")
        planted = command[:wait] + command[wait + 2 :]
        self.assertTrue(any("secrets.env lacks" in problem for problem in store_problems("gws personal modify", planted, stored_keys())))

    def test_a_variable_left_empty_is_caught(self) -> None:
        command = broker_commands()["gws personal read"]
        name = requested(command)[0][0]
        planted = [f"{name}=" if arg.split("=", 1)[0] == name else arg for arg in command]
        self.assertTrue(any("but its program reads" in problem for problem in variable_problems("gws personal read", planted)))

    def test_mailbox_scrubs_each_name_and_variable_its_commands_use(self) -> None:
        patterns = tomllib.loads((DOTFILES / "mailbox.toml").read_text())["scrub_env_patterns"]
        self.assertEqual(scrub_problems(patterns, broker_commands()), [])

    def test_a_name_no_scrub_pattern_matches_is_caught(self) -> None:
        command = broker_commands()["mailbox personal read_credential_cmd"]
        planted = {"mailbox personal planted": ["EXAMPLE_KEY=GWS_PERSONAL_READ_OAUTH" if arg.split("=", 1)[0] == requested(command)[0][0] else arg for arg in command]}
        self.assertEqual(scrub_problems(["GWS_*_OAUTH"], planted), ["no scrub_env_patterns entry matches EXAMPLE_KEY"])


if __name__ == "__main__":
    unittest.main()
