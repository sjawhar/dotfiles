"""Exercise scripts/http-url with Bun and with a PATH that does not contain Bun."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "http-url"
BUN_MISSING = (
    "http-url: bun is not on PATH; http-url reads URLs only with Bun's own new URL, "
    "as the Envoy session plugin does\n"
)


class HttpUrl(unittest.TestCase):
    def helper(
        self, source: str, *, with_bun: bool = True, cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as scratch:
            bin_dir = Path(scratch)
            bash = shutil.which("bash")
            assert bash is not None, "bash is required"
            (bin_dir / "bash").symlink_to(bash)
            if with_bun:
                bun = shutil.which("bun")
                assert bun is not None, "bun is required"
                (bin_dir / "bun").symlink_to(bun)
            return subprocess.run(
                [str(HELPER)], input=source, capture_output=True, text=True,
                cwd=cwd, env={"PATH": str(bin_dir)}, timeout=10, check=False,
            )

    def test_whatwg_addresses_and_refusals(self) -> None:
        accepted = ["http://127.1:9020", "http://2130706433:9020"]
        refused = ["http://127.0.0.1:65536", "http://127.0.0.256:9020", "http://[::1]x:9020", "ftp://x", 42]
        result = self.helper(json.dumps([{"value": value, "trim": False} for value in [*accepted, *refused]]))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout), [
            {"value": value, "protocol": "http", "hostname": "127.0.0.1", "origin": "http://127.0.0.1:9020"}
            for value in accepted
        ] + [None] * len(refused))

    def test_does_not_load_bun_preload_or_dotenv_from_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            cwd = Path(scratch)
            _ = (cwd / "bunfig.toml").write_text('preload = ["./p.js"]\n', encoding="utf-8")
            _ = (cwd / ".env").write_text("HTTP_URL_PRELOAD_MARKER=dotenv-value\n", encoding="utf-8")
            _ = (cwd / "p.js").write_text(
                'await Bun.write("preload-ran", "ran");\n'
                + 'console.error("preload ran", process.env.HTTP_URL_PRELOAD_MARKER);\n'
                + 'console.log = () => process.stdout.write("preload replaced the result\\n");\n',
                encoding="utf-8",
            )
            url = "http://127.0.0.1:9020"
            result = self.helper(json.dumps([{"value": url, "trim": False}]), cwd=cwd)
            self.assertFalse((cwd / "preload-ran").exists(), "Bun ran the working directory's preload")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(json.loads(result.stdout), [
                {"value": url, "protocol": "http", "hostname": "127.0.0.1", "origin": url},
            ])

    def test_only_value_retains_userinfo(self) -> None:
        url = "HTTP://User:Pass@Hub.Example:80/x"
        result = self.helper(json.dumps([{"value": url, "trim": False}]))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), [{
            "value": url, "protocol": "http", "hostname": "hub.example", "origin": "http://hub.example",
        }])

    def test_trim_controls_javascript_whitespace(self) -> None:
        url = "\u00a0http://h/\ufeff"
        result = self.helper(json.dumps([{"value": url, "trim": trim} for trim in (True, False)]))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), [
            {"value": "http://h/", "protocol": "http", "hostname": "h", "origin": "http://h"}, None,
        ])

    def test_invalid_input_has_no_value_in_the_error(self) -> None:
        for invalid in ('{ "SECRET"', '"SECRET"', '[{"value":"SECRET"}]', '[{"value":"SECRET","trim":"SECRET"}]'):
            with self.subTest(invalid=invalid):
                result = self.helper(invalid)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertTrue(result.stderr.startswith("http-url: "), result.stderr)
                self.assertNotIn("SECRET", result.stderr)

    def test_missing_bun_refuses_without_reading_input(self) -> None:
        result = self.helper("not JSON", with_bun=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (69, "", BUN_MISSING))
