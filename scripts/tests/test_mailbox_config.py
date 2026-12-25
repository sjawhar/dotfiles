#!/usr/bin/env python3
"""mailbox.toml puts the personal and wren accounts on Google's Gmail MCP server and keeps theorem on
Gmail's REST API, and mise.toml pins a mailbox that can read that file.

personal and wren move to Google's Gmail MCP servers before 2027-02-01. That server has no profile or
send-as read, so an account with `backend = "mcp"` lists its own addresses, and a reply takes them out
of its recipients. On REST, mailbox takes out the profile address and the default send-as address,
which for each of these accounts is its own address. mailbox allows `addresses` only on an MCP account
(internal/auth/config.go, compileBackend), and a mailbox before 2.4.0 refuses `backend` as an unknown
key, so the pin must be 2.4.0 or later.
"""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path
from typing import cast

DOTFILES = Path(__file__).resolve().parents[2]
MCP_ADDRESSES = {"personal": "sami@thecybermonk.com", "wren": "wren@thecybermonk.com"}
FIRST_MCP_RELEASE = (2, 4, 0)


def account(name: str) -> dict[str, object]:
    accounts = cast(dict[str, dict[str, object]], tomllib.loads((DOTFILES / "mailbox.toml").read_text())["accounts"])
    return accounts[name]


class MailboxConfigTest(unittest.TestCase):
    def test_personal_and_wren_use_the_mcp_server_with_their_own_address(self) -> None:
        for name, address in MCP_ADDRESSES.items():
            with self.subTest(account=name):
                config = account(name)
                self.assertEqual(config.get("backend"), "mcp")
                self.assertEqual(config.get("addresses"), [address])

    def test_theorem_stays_on_rest(self) -> None:
        theorem = account("theorem")
        self.assertNotIn("backend", theorem)
        self.assertNotIn("addresses", theorem)

    def test_the_mailbox_pin_reads_the_mcp_backend(self) -> None:
        tools = cast(dict[str, dict[str, str]], tomllib.loads((DOTFILES / "mise.toml").read_text())["tools"])
        version = tools["github:sjawhar/mailbox"]["version"]
        self.assertGreaterEqual(tuple(int(part) for part in version.split(".")), FIRST_MCP_RELEASE, version)


if __name__ == "__main__":
    _ = unittest.main()
