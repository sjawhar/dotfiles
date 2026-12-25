#!/usr/bin/env python3
"""Exercise prepublication scans through the gh shim, without contacting GitHub."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, ROOT, write_executable
from test_jj_lock_shim import real_binary

GH = ROOT / "shims" / "gh"
REPO = "cybermonklabs/legion"
CANARY = "pn-canary-e7376b65"
RULES = f'[[rules]]\nid = "fixture-private-name"\nregex = "{CANARY}"\n'


def folded_base64(value: str) -> str:
    # Fold at whole base64 groups so the canary is present only after decoding.
    encoded = base64.b64encode(value.encode()).decode()
    return "\n".join(encoded[i:i + 4] for i in range(0, len(encoded), 4))


class GhPrivateNames(BoundedTestCase):
    calls: Path  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns the fixture.
    rules: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.calls = self.root / "calls"
        fake_gh = write_executable(self.root / "bin" / "gh", r'''#!/bin/bash
if [[ "$1 $2" == 'api graphql' && " $* " == *'query PrivateNamesRepositories('* ]]; then
    printf '%s\0' "$@" >> "$CALLS.lookup"
    if [[ -n "${GRAPHQL_LOOKUP_WITH_LEGION:-}" && " $* " == *' ids[]=R_legion '* ]]; then
        printf '%s\n' "$GRAPHQL_LOOKUP_WITH_LEGION"
    else
        printf '%s\n' "$GRAPHQL_LOOKUP"
    fi
    exit 0
fi
if [[ "$1" == api && "$2" == repositories/* && $# == 2 ]]; then
    printf '%s\0' "$@" >> "$CALLS.lookup"
    printf '%s\n' "$REST_LOOKUP"
    exit 0
fi
printf '%s\0' "$@" >> "$CALLS"
printf '%s' "${GH_PROMPT_DISABLED:-}" > "$CALLS.prompt"
if [[ -n "${MUTATE_PATH:-}" ]]; then
    printf '%s' "$MUTATION" > "$MUTATE_PATH"
fi
if [[ -n "${MUTATE_REMOTE:-}" ]]; then
    git remote set-url origin "$MUTATE_REMOTE" || exit
    endpoint=$2
    remote=$(git remote get-url origin) || exit
    printf '%s' "${endpoint//\{owner\}\/\{repo\}/${remote#https:\/\/github.com\/}}" > "$CALLS.endpoint"
fi
while (($#)); do
    file=
    case "$1" in
        --body-file=* | --input=*) file=${1#*=} ;;
        --body-file | --input) shift; file=$1 ;;
        -F)
            shift
            if [[ "$1" == *=@* ]]; then file=${1#*=@}; else file=$1; fi
            ;;
        -F*=@*) file=${1#*=@} ;;
    esac
    if [[ "$file" == - ]]; then
        cat
    elif [[ -n "$file" ]]; then
        cat -- "$file"
    fi
    shift
done
''')
        self.rules = self.xdg / "gitleaks" / "private-names.toml"
        self.rules.parent.mkdir()
        _ = self.rules.write_text(RULES, encoding="utf-8")
        self.env = {
            "PATH": os.pathsep.join([str(fake_gh.parent), str(real_binary("gitleaks").parent), os.defpath]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "CALLS": str(self.calls),
            "GIT_CONFIG_NOSYSTEM": "1",
            "KNIVES_GH_BYPASS": "1",
            # The check is off by default (scripts/leak-check.sh, dispatch://INFRA-3905). These
            # cases are about what it does when it runs, so each names it on; its off cases are in
            # test_leak_check_off.py.
            "DOTFILES_LEAK_CHECK": "on",
        }

    def gh(self, *args: str, stdin: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        self.calls.unlink(missing_ok=True)
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(GH), *args], cwd=self.root, env={**self.env, **env}, input=stdin,
        )
        return result

    def refused(self, result: subprocess.CompletedProcess[str]) -> None:
        if self.calls.exists():
            self.fail(f"gh was called with {self.calls.read_bytes()!r}")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(CANARY, result.stderr + result.stdout)

    def found(self, result: subprocess.CompletedProcess[str]) -> None:
        self.refused(result)
        self.assertIn("fixture-private-name", result.stderr)

    def sent(self, result: subprocess.CompletedProcess[str], *args: str) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_bytes().split(b"\0"), [*(arg.encode() for arg in args), b""])

    def sent_file(self, result: subprocess.CompletedProcess[str], *args: str, prefix: str = "", body: str) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = self.calls.read_text().split("\0")[:-1]
        self.assertEqual(actual[:-1], list(args))
        self.assertTrue(actual[-1].startswith(prefix))
        self.assertRegex(actual[-1].removeprefix(prefix), r"^/dev/fd/\d+$")
        self.assertEqual(result.stdout, body)

    def test_pr_create_checks_body(self) -> None:
        self.check_text("pr", "create", "-R", REPO, "--title", "Clean title", "--body")

    def test_pr_comment_checks_body(self) -> None:
        self.check_text("pr", "comment", "17", "-R", REPO, "--body")

    def test_repo_flag_before_the_command_still_targets_legion(self) -> None:
        self.check_text("--repo", REPO, "pr", "comment", "17", "--body", GH_REPO="other/repo")

    def test_flags_before_the_subcommand_still_scan_the_body(self) -> None:
        args = ("pr", "--repo", REPO, "--body", CANARY, "comment", "17")
        self.found(self.gh(*args))

    def test_pr_edit_checks_title_and_uses_positional_url(self) -> None:
        self.check_text("pr", "edit", f"https://github.com/{REPO}/pull/17", "-t", GH_REPO="other/repo")

    def test_pr_review_checks_body(self) -> None:
        self.check_text("pr", "review", "17", "--approve", "-b")

    def test_issue_create_checks_title_under_old_repo_name(self) -> None:
        self.check_text("issue", "create", "-RsJaWhAr/LeGiOn", "-b", "clean", "-t")

    def test_issue_edit_checks_body_file(self) -> None:
        body_file = self.root / "body"
        args = ("issue", "edit", "17", f"--body-file={body_file}")
        _ = body_file.write_text(CANARY, encoding="utf-8")
        self.found(self.gh(*args, GH_REPO=REPO))
        body = "Clean body\n\n"
        _ = body_file.write_text(body, encoding="utf-8")
        self.sent_file(self.gh(*args, GH_REPO=REPO), *args[:-1], prefix="--body-file=", body=body)

    def test_replays_checked_file_even_when_original_changes_at_dispatch(self) -> None:
        body_file = self.root / "body"
        clean = '{"body":"Clean text"}\n\n'
        cases = (
            ("pr", "edit", "17", f"--body-file={body_file}"),
            ("api", f"repos/{REPO}/issues/17/comments", "--input", str(body_file)),
            ("api", f"repos/{REPO}/issues/17/comments", f"-Fbody=@{body_file}"),
        )
        for args in cases:
            with self.subTest(args=args):
                _ = body_file.write_text(clean, encoding="utf-8")
                result = self.gh(*args, GH_REPO=REPO, MUTATE_PATH=str(body_file), MUTATION=CANARY)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.calls.exists())
                self.assertEqual(body_file.read_text(), CANARY, "the mutation must happen")
                self.assertEqual(result.stdout, clean)

    def test_issue_comment_scans_stdin_and_replays_clean_text(self) -> None:
        args = ("issue", "comment", "17", "-F", "-")
        self.found(self.gh(*args, stdin=CANARY, GH_REPO=REPO))
        body = "Clean notes\n\n"
        result = self.gh(*args, stdin=body, GH_REPO=REPO)
        self.sent(result, *args)
        self.assertEqual(result.stdout, body)

    def test_clean_pr_cannot_open_an_editor_after_scanning(self) -> None:
        args = ("pr", "create", "-R", REPO, "-t", "Clean title", "-b", "Clean text")
        self.sent(self.gh(*args), *args)
        self.assertEqual(self.calls.with_suffix(".prompt").read_text(), "1")

    def test_new_check_reuses_stdin_already_buffered_for_the_shared_check(self) -> None:
        check = write_executable(self.root / "shared-check", """#!/bin/bash
[[ -n "$PUBLIC_LEAK_CHECK_STDIN" ]] || exit 4
cat "$PUBLIC_LEAK_CHECK_STDIN" > "$CALLS.shared"
""")
        args = ("issue", "comment", "17", "-F", "-")
        env = {"GH_REPO": REPO, "AGENT_SHIM_AGENT": "1", "PUBLIC_LEAK_CHECK": str(check)}
        self.found(self.gh(*args, stdin=CANARY, **env))
        self.assertEqual(self.calls.with_suffix(".shared").read_text(), CANARY)
        body = "Clean notes\n\n"
        result = self.gh(*args, stdin=body, **env)
        self.sent(result, *args)
        self.assertEqual(result.stdout, body)
        self.assertEqual(self.calls.with_suffix(".shared").read_text(), body)

    def test_process_substitution_is_scanned_then_replayed(self) -> None:
        body_file = self.root / "body"
        argv = ["/bin/bash", "-c", 'exec "$1" pr edit 17 --body-file=<(cat "$2")',
                "process-substitution", str(GH), str(body_file)]
        for body in (CANARY, "Clean text\n\n"):
            with self.subTest(clean=body != CANARY):
                _ = body_file.write_text(body, encoding="utf-8")
                result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
                    argv, cwd=self.root, env={**self.env, "GH_REPO": REPO},
                )
                if body == CANARY:
                    self.found(result)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(self.calls.exists())
                    self.assertEqual(result.stdout, body)

    def test_api_checks_implicit_post(self) -> None:
        self.check_text("api", f"repos/{REPO}/issues/17/comments", "-f", prefix="body=")

    def test_title_and_body_source_matrix(self) -> None:
        for group, args in (("pr", ("create", "--body", "Clean text")), ("issue", ("edit", "17"))):
            with self.subTest(command=(group, args[0]), source="title"):
                self.check_text(group, *args, "--title")
        body_file = self.root / "body"
        # Each operation already has a test above. Check its other body sources too.
        cases = (
            (("pr", "create", "-t", "Clean title"), ("file", "stdin")),
            (("pr", "edit", "17"), ("inline", "file", "stdin")),
            (("pr", "comment", "17"), ("file", "stdin")),
            (("pr", "review", "17", "--approve"), ("file", "stdin")),
            (("issue", "create", "-t", "Clean title"), ("inline", "file", "stdin")),
            (("issue", "edit", "17"), ("inline", "stdin")),
            (("issue", "comment", "17"), ("inline", "file")),
        )
        for prefix, sources in cases:
            for source in sources:
                with self.subTest(command=prefix[:2], source=source):
                    if source == "inline":
                        self.check_text(*prefix, "--body")
                        continue
                    args = (*prefix, "-F", str(body_file) if source == "file" else "-")
                    for body in (CANARY, "Clean body\n"):
                        _ = body_file.write_text(body, encoding="utf-8")
                        result = self.gh(*args, stdin=body if source == "stdin" else None, GH_REPO=REPO)
                        if body == CANARY:
                            self.found(result)
                        else:
                            if source == "stdin":
                                self.sent(result, *args)
                                self.assertEqual(result.stdout, body)
                            else:
                                self.sent_file(result, *args[:-1], body=body)

    def check_text(self, *args: str, prefix: str = "", **env: str) -> None:
        env = {"GH_REPO": REPO, **env}
        self.found(self.gh(*args, prefix + CANARY, **env))
        clean = (*args, prefix + "Clean text")
        self.sent(self.gh(*clean, **env), *clean)

    def test_out_of_scope_calls_do_not_need_rules(self) -> None:
        self.rules.unlink()
        for args in (
            ("pr", "comment", "17", "-R", "somewhere/else", "--body", CANARY),
            ("pr", "view", "17", "-R", REPO),
            ("api", f"repos/{REPO}/issues", "-XGET", "-f", f"body={CANARY}"),
            ("release", "create", "v1", "-R", REPO, "-n", CANARY),
            ("api", f"repos/{REPO}/releases", "-f", f"body={CANARY}"),
        ):
            with self.subTest(args=args):
                self.sent(self.gh(*args), *args)
                self.assertEqual(self.calls.with_suffix(".prompt").read_text(), "")

    def test_missing_rules_print_the_push_scanners_install_command(self) -> None:
        self.rules.unlink()
        configured = self.root / "rules-override.toml"
        args = ("pr", "edit", "17", "-R", REPO, "--body", "Clean body")
        for env, expected in (
            ({}, self.rules),
            ({"XDG_CONFIG_HOME": ""}, self.home / ".config/gitleaks/private-names.toml"),
            ({"PRIVATE_NAMES_GITLEAKS_CONFIG": str(configured)}, configured),
            ({"PRIVATE_NAMES_GITLEAKS_CONFIG": "relative.toml"}, Path("relative.toml")),
        ):
            with self.subTest(rules=expected):
                result = self.gh(*args, **env)
                self.refused(result)
                hook: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
                    [str(ROOT / "scripts" / "private-names-pre-push"), "origin", f"https://github.com/{REPO}.git"],
                    cwd=self.root, env={**self.env, **env},
                )
                fix = f'  install -D -m 0644 <the deployment\'s private-names rules file> "{expected}"'
                self.assertIn(fix, hook.stderr.splitlines())
                self.assertIn(fix, result.stderr.splitlines())

    def test_malformed_rules_fail_closed(self) -> None:
        _ = self.rules.write_text('[[rules]\n', encoding="utf-8")
        self.refused(self.gh("issue", "comment", "17", "-R", REPO, "-b", "Clean body"))

    def test_missing_gitleaks_fail_closed(self) -> None:
        result = self.gh("pr", "comment", "17", "-R", REPO, "-b", "Clean body", PATH=str(self.root / "bin"))
        self.refused(result)
        self.assertIn("Install Gitleaks 8.30.1", result.stderr)

    def test_interactive_edit_cannot_publish_unseen_text(self) -> None:
        result = self.gh("pr", "edit", "17", "-R", REPO)
        self.refused(result)
        self.assertIn("Supply an edit flag", result.stderr)

    def test_api_checks_files_and_attached_short_flags(self) -> None:
        body_file = self.root / "body"
        _ = body_file.write_text(CANARY, encoding="utf-8")
        payload = self.root / "input.json"
        _ = payload.write_text(r'{"body":"p\u006e-canary-e7376b65"}', encoding="utf-8")
        cases = (
            ("api", f"repos/{REPO}/issues/17/comments", f"-fbody={CANARY}"),
            ("api", "repos/{owner}/{repo}/pulls/17", "--method=PATCH", "-F", f"body=@{body_file}"),
            ("api", f"https://api.github.com/repos/{REPO}/pulls/17", "-XPATCH", "--input", str(payload)),
            ("api", f"repos/{REPO}/issues/17/comments", "-F", "body=@-"),
        )
        for args in cases:
            with self.subTest(args=args):
                self.found(self.gh(*args, stdin=CANARY, GH_REPO=REPO))

    def test_api_stdin_payload_is_scanned_and_replayed(self) -> None:
        args = ("api", f"repos/{REPO}/pulls/17/reviews", "--input=-")
        self.found(self.gh(*args, stdin=f'{{\"body\":\"{CANARY}\"}}'))
        clean = '{\"body\":\"Clean text\"}\\n'
        result = self.gh(*args, stdin=clean)
        self.sent(result, *args)
        self.assertEqual(result.stdout, clean)

    def test_close_reopen_merge_and_put_review_are_scanned(self) -> None:
        for group in ("pr", "issue"):
            for verb in ("close", "reopen"):
                with self.subTest(group=group, verb=verb):
                    self.check_text(group, verb, "17", "--comment")
        for flag in ("--subject", "--body"):
            with self.subTest(flag=flag):
                self.check_text("pr", "merge", "17", "--squash", flag)
        with self.subTest(flag="--body-file"):
            args = ("pr", "merge", "17", "--squash", "--body-file", "-")
            self.found(self.gh(*args, stdin=CANARY, GH_REPO=REPO))
            self.sent(self.gh(*args, stdin="Clean text", GH_REPO=REPO), *args)
        with self.subTest(method="PUT"):
            self.check_text("api", f"repos/{REPO}/pulls/17/reviews/19", "-XPUT", "-f", prefix="body=")

    def test_normal_aliases_expand_and_shell_alias_does_not_run(self) -> None:
        config = self.xdg / "gh" / "config.yml"
        config.parent.mkdir()
        _ = config.write_text(json.dumps({"aliases": {
            "say": f"pr comment -R {REPO} $1 --body '$2'",
            "pr say": f"pr comment -R {REPO}",
            "shell-write": "!gh pr comment 17",
        }}))
        for argv in (("say", "17", CANARY), ("pr", "say", "17", "-b", CANARY)):
            with self.subTest(alias=argv[0]):
                self.found(self.gh(*argv))
        clean = ("pr", "comment", "-R", REPO, "17", "--body", "Clean text")
        self.sent(self.gh("say", "17", "Clean text"), *clean)
        result = self.gh("shell-write", "-R", REPO, "-b", CANARY)
        self.refused(result)
        self.assertIn("shell alias", result.stderr)

    def test_graphql_finding_resolves_the_target_without_sending_the_mutation(self) -> None:
        query = 'mutation($id:ID!,$body:String!) { addComment(input:{subjectId:$id,body:$body}) { clientMutationId } }'
        base = ("api", "graphql", "-f", f"query={query}", "-f", "id=I_target", "-f")
        args = (*base, f"body={CANARY}")
        lookup = self.calls.with_suffix(".lookup")
        for repo in (REPO, "sjawhar/legion", None, "other/project"):
            with self.subTest(repo=repo):
                lookup.unlink(missing_ok=True)
                node = {"repository": {"nameWithOwner": repo}} if repo else None
                result = self.gh(*args, GRAPHQL_LOOKUP=json.dumps({"data": {"nodes": [node]}}))
                if repo != "other/project":
                    self.found(result)
                else:
                    self.sent(result, *args)
                request = lookup.read_bytes()
                self.assertIn(b"ids[]=I_target", request)
                self.assertNotIn(CANARY.encode(), request)
                self.assertEqual(request.count(b"query PrivateNamesRepositories("), 1)
        lookup.unlink()
        clean = (*base, "body=Clean text")
        self.sent(self.gh(*clean), *clean)
        self.assertFalse(lookup.exists())

    def test_graphql_inline_ids_and_json_input_are_scanned(self) -> None:
        args = ("api", "graphql", "--input=-")
        query = f'mutation {{ createIssue(input:{{repositoryId:"R_target",title:"{CANARY}"}}) {{ issue {{ id }} }} }}'
        self.found(self.gh(*args, stdin=json.dumps({"query": query}), GRAPHQL_LOOKUP=json.dumps({
            "data": {"nodes": [{"nameWithOwner": REPO}]},
        })))
        self.assertIn(b"ids[]=R_target", self.calls.with_suffix(".lookup").read_bytes())
        self.assertNotIn(CANARY.encode(), self.calls.with_suffix(".lookup").read_bytes())

    def test_graphql_block_string_quote_runs_do_not_hide_a_mutation(self) -> None:
        args = ("api", "graphql", "--input=-")
        lookup = self.calls.with_suffix(".lookup")
        response = json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})
        for closing in ('\\""""y"', '\\"""""', '""""""y"', '\\""""""y"'):
            with self.subTest(closing=closing):
                lookup.unlink(missing_ok=True)
                fragment = 'fragment F on Repository { issues(labels: ["""a' + closing + ']) { totalCount } }\n'
                mutation = (f'mutation Write {{ createIssue(input:{{repositoryId:"R_legion",title:"{CANARY}"}})'
                            ' { issue { repository { ...F } } } }\n')
                read = 'query Read { viewer { login } }'
                query = fragment + mutation + '# """]) { totalCount } query { viewer { login } }\n' + read
                self.found(self.gh(*args, stdin=json.dumps({"query": query, "operationName": "Write"}),
                                   GRAPHQL_LOOKUP=response))
                self.assertIn(b"ids[]=R_legion", lookup.read_bytes())

                lookup.unlink()
                body = json.dumps({"query": query, "operationName": "Read"}) + "\n"
                result = self.gh(*args, stdin=body)
                self.sent(result, *args)
                self.assertEqual(result.stdout, body)
                self.assertFalse(lookup.exists())

    def test_graphql_block_string_can_close_at_a_final_escaped_triple(self) -> None:
        args = ("api", "graphql", "--input=-")
        for default in (r'"""example\"""', r'"""example\""" suffix"""'):
            with self.subTest(default=default):
                query = f'query Read($name:String = {default}) {{ repository(owner:"cybermonklabs",name:$name) {{ id }} }}'
                body = json.dumps({"query": query}) + "\n"
                result = self.gh(*args, stdin=body)
                self.sent(result, *args)
                self.assertEqual(result.stdout, body)
                self.assertFalse(self.calls.with_suffix(".lookup").exists())

        body = json.dumps({"query": f'mutation {{ createIssue(input:{{title:"""{CANARY}'})
        result = self.gh(*args, stdin=body)
        self.refused(result)
        self.assertIn("Could not read the GraphQL block string", result.stderr)

    def test_graphql_without_a_block_delimiter_reads_two_quoted_values(self) -> None:
        args = ("api", "graphql", "--input=-")
        query = 'query Read { nodes(ids:["""I_fixture"]) @skip(if:true) { id } }'
        body = json.dumps({"query": query}) + "\n"
        result = self.gh(*args, stdin=body)
        self.sent(result, *args)
        self.assertEqual(result.stdout, body)
        self.assertFalse(self.calls.with_suffix(".lookup").exists())

    def test_graphql_mutation_with_an_unmatched_trailing_quote_is_refused(self) -> None:
        query = ('query Read { viewer { login } } mutation Write { '
                 'createIssue(input:{repositoryId:"R_fixture",title:"Clean text"}) { issue { id } } } "')
        body = json.dumps({"query": query, "operationName": "Write"})
        result = self.gh("api", "graphql", "--input=-", stdin=body)
        self.refused(result)
        self.assertIn("Could not read the GraphQL quoted string", result.stderr)
        self.assertFalse(self.calls.with_suffix(".lookup").exists())

    def test_graphql_refuses_comment_boundaries_that_github_may_read_differently(self) -> None:
        args = ("api", "graphql", "--input=-")
        lookup = self.calls.with_suffix(".lookup")
        mutation = (f'mutation Write {{ createIssue(input:{{repositoryId:"R_legion",title:"{CANARY}"}})'
                    ' { issue { id } } }')
        for query in ('#\r"""\n' + mutation + '\n# """', "#\r" + mutation):
            with self.subTest(query=query):
                lookup.unlink(missing_ok=True)
                result = self.gh(*args, stdin=json.dumps({"query": query}))
                self.refused(result)
                self.assertIn("Ambiguous GraphQL comment", result.stderr)
                self.assertFalse(lookup.exists())

        for tail in ("", " \t,\ufeff"):
            with self.subTest(tail=tail):
                lookup.unlink(missing_ok=True)
                body = json.dumps({"query": "# comment\r" + tail + "\nquery Read { viewer { login } }"}) + "\n"
                result = self.gh(*args, stdin=body)
                self.sent(result, *args)
                self.assertEqual(result.stdout, body)
                self.assertFalse(lookup.exists())

    def test_graphql_scans_the_block_value_with_both_backslashes(self) -> None:
        pattern = r'(?m)^one\\"""two\\$'
        _ = self.rules.write_text(f"[[rules]]\nid = \"fixture-private-name\"\nregex = '''{pattern}'''\n")
        query = (r'mutation { createIssue(input:{repositoryId:"R_legion",title:"""one\"""two\"""})'
                 ' { issue { id } } }')
        response = json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})
        self.found(self.gh("api", "graphql", "--input=-", stdin=json.dumps({"query": query}), GRAPHQL_LOOKUP=response))
        self.assertIn(b"ids[]=R_legion", self.calls.with_suffix(".lookup").read_bytes())

    def test_graphql_scans_block_whitespace_as_github_stores_it(self) -> None:
        response = json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})
        lookup = self.calls.with_suffix(".lookup")
        cases = (
            ("alpha\r\nbeta", r"alpha\r\nbeta"),
            ("alpha\n\tbeta", r"alpha\n\tbeta"),
            ("\r\n  alpha\r\n", r"alpha\r"),
            ("indented\n  fixture", r"indented\nfixture"),
        )
        for value, pattern in cases:
            with self.subTest(value=value):
                _ = self.rules.write_text(f"[[rules]]\nid = \"fixture-private-name\"\nregex = '''(?m)^{pattern}$'''\n")
                lookup.unlink(missing_ok=True)
                query = (f'mutation {{ createIssue(input:{{repositoryId:"R_legion",title:"""{value}"""}})'
                         ' { issue { id } } }')
                self.found(self.gh("api", "graphql", "--input=-", stdin=json.dumps({"query": query}),
                                   GRAPHQL_LOOKUP=response))
                self.assertIn(b"ids[]=R_legion", lookup.read_bytes())

    def test_graphql_mutation_includes_ids_from_fragments_in_its_read(self) -> None:
        query = ('mutation Outside { addComment(input:{subjectId:"I_other",body:"Clean"}) { clientMutationId } ...Outer } '
                 'fragment Outer on Mutation { ...More } fragment More on Mutation { reply: addPullRequestReviewThreadReply('
                 f'input:{{pullRequestReviewThreadId:"PRRT_legion",body:"{CANARY}"}}) {{ clientMutationId }} }}')
        self.found(self.gh("api", "graphql", "-f", "operationName=Outside", "-f", f"query={query}", GRAPHQL_LOOKUP=json.dumps({
            "data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}},
                               {"pullRequest": {"repository": {"nameWithOwner": REPO}}}]},
        })))
        read = self.calls.with_suffix(".lookup").read_bytes()
        self.assertIn(b"ids[]=I_other", read)
        self.assertIn(b"ids[]=PRRT_legion", read)
        self.assertNotIn(CANARY.encode(), read)

    def test_unselected_graphql_operation_fragment_is_not_a_target(self) -> None:
        selected = (f'mutation Outside {{ addComment(input:{{subjectId:"I_other",body:"{CANARY}"}})'
                    ' { clientMutationId } }')
        unselected = (' mutation Inside { ...Legion } fragment Legion on Mutation '
                      '{ addComment(input:{subjectId:"I_legion",body:"Clean"}) { clientMutationId } }')
        response = json.dumps({"data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}}]}})
        lookup = self.calls.with_suffix(".lookup")
        for query in (selected, selected + unselected):
            with self.subTest(other_operation=query != selected):
                lookup.unlink(missing_ok=True)
                args = ("api", "graphql", "-f", "operationName=Outside", "-f", f"query={query}")
                self.sent(self.gh(*args, GRAPHQL_LOOKUP=response), *args)
                read = lookup.read_bytes()
                self.assertIn(b"ids[]=I_other", read)
                self.assertNotIn(b"ids[]=I_legion", read)

    def test_graphql_query_is_unchanged_even_without_rules(self) -> None:
        self.rules.unlink()
        args = ("api", "graphql", "-f", f'query=query {{ search(query:"{CANARY}", type:ISSUE, first:1) {{ issueCount }} }}')
        self.sent(self.gh(*args), *args)

    def test_commit_comments_and_repository_id_endpoints_are_scanned(self) -> None:
        with self.subTest(endpoint="commit comment"):
            self.check_text("api", f"repos/{REPO}/commits/abcd/comments", "-f", prefix="body=")
        args = ("api", "repositories/123/issues/17/comments", "-f", f"body={CANARY}")
        for repo in (REPO, None, "other/project"):
            with self.subTest(repo=repo):
                self.calls.with_suffix(".lookup").unlink(missing_ok=True)
                result = self.gh(*args, REST_LOOKUP=json.dumps({"full_name": repo}))
                if repo == "other/project":
                    self.sent(result, *args)
                else:
                    self.found(result)
                self.assertEqual(self.calls.with_suffix(".lookup").read_bytes(), b"api\0repositories/123\0")

    def test_nonnumeric_repository_id_does_not_reach_the_lookup(self) -> None:
        lookup = self.calls.with_suffix(".lookup")
        for endpoint in (
            f"repositories/{CANARY}/contents/docs.txt",
            f"repositories/%70{CANARY[1:]}/contents/docs.txt",
        ):
            with self.subTest(endpoint=endpoint):
                lookup.unlink(missing_ok=True)
                result = self.gh("api", endpoint, "-XDELETE", "-f", f"message={CANARY}",
                                 REST_LOOKUP=json.dumps({"full_name": REPO}))
                self.found(result)
                self.assertFalse(lookup.exists(), "a nonnumeric ID reached the metadata lookup")

    def test_rest_history_write_fields_are_scanned(self) -> None:
        cases = (
            ("PUT", "pulls/17/merge", "commit_title"),
            ("PUT", "pulls/17/merge", "commit_message"),
            ("PUT", "contents/docs/note.txt", "message"),
            ("POST", "git/blobs", "content"),
            ("POST", "git/trees", "tree[][path]"),
            ("POST", "git/trees", "tree[][content]"),
            ("POST", "git/commits", "message"),
            ("POST", "merges", "commit_message"),
            ("POST", "git/tags", "tag"),
            ("POST", "git/tags", "message"),
        )
        for method, endpoint, field in cases:
            with self.subTest(endpoint=endpoint, field=field):
                self.check_text("api", f"repos/{REPO}/{endpoint}", "-X", method, "-f", prefix=f"{field}=")

    def test_rest_history_ref_creation_but_not_ref_move_is_scanned(self) -> None:
        self.check_text("api", f"repos/{REPO}/git/refs", "-XPOST", "-f", prefix="ref=refs/heads/")
        self.rules.unlink()
        args = ("api", f"repos/{REPO}/git/refs/heads/main", "-XPATCH", "-f", f"sha={CANARY}")
        self.sent(self.gh(*args), *args)

    def test_rest_history_paths_and_base64_content_are_scanned(self) -> None:
        with self.subTest(form="path"):
            bad_path = ("api", f"repos/{REPO}/contents/docs/{CANARY}.txt", "-XPUT", "-f", "message=Clean text")
            self.found(self.gh(*bad_path))
            clean_path = ("api", f"repos/{REPO}/contents/docs/clean.txt", *bad_path[2:])
            self.sent(self.gh(*clean_path), *clean_path)
        for endpoint, method in (("contents/docs/note.txt", "PUT"), ("git/blobs", "POST")):
            with self.subTest(endpoint=endpoint, form="field"):
                args = ("api", f"repos/{REPO}/{endpoint}", "-X", method, "-f", "encoding=base64", "-f")
                encoded = base64.b64encode(CANARY.encode()).decode()
                self.found(self.gh(*args, f"content={encoded}"))
                clean = (*args, "content=Q2xlYW4gdGV4dA==")
                self.sent(self.gh(*clean), *clean)
            with self.subTest(endpoint=endpoint, form="stdin"):
                args = ("api", f"repos/{REPO}/{endpoint}", "-X", method, "--input=-")
                bad_json = json.dumps({"encoding": "base64", "content": base64.b64encode(CANARY.encode()).decode()})
                self.found(self.gh(*args, stdin=bad_json))
                clean_json = '{"encoding":"base64","content":"Q2xlYW4gdGV4dA=="}\n'
                result = self.gh(*args, stdin=clean_json)
                self.sent(result, *args)
                self.assertEqual(result.stdout, clean_json)

    def test_pr_revert_checks_title_body_and_stdin(self) -> None:
        for flag in ("--title", "--body", "--body-file"):
            with self.subTest(flag=flag):
                args = ("pr", "revert", "17", flag)
                if flag == "--body-file":
                    args = (*args, "-")
                    self.found(self.gh(*args, stdin=CANARY, GH_REPO=REPO))
                    clean = "Clean revert notes\n"
                    result = self.gh(*args, stdin=clean, GH_REPO=REPO)
                    self.sent(result, *args)
                    self.assertEqual(result.stdout, clean)
                else:
                    self.check_text(*args)

    def test_delete_contents_checks_commit_message_and_path(self) -> None:
        args = ("api", "-XDELETE", "-f", "sha=0123")
        with self.subTest(source="message"):
            self.check_text(*args, f"repos/{REPO}/contents/a.txt", "-f", prefix="message=")
        with self.subTest(source="path"):
            bad = (*args, f"repos/{REPO}/contents/docs/{CANARY}.txt", "-f", "message=Clean text")
            self.found(self.gh(*bad))
            clean = (*args, f"repos/{REPO}/contents/docs/clean.txt", "-f", "message=Clean text")
            self.sent(self.gh(*clean), *clean)

    def test_graphql_branch_commit_checks_message_and_change_paths(self) -> None:
        args = ("api", "graphql", "--input=-")
        for field in ("headline", "body", "addition path", "deletion path"):
            with self.subTest(field=field):
                self.found(self.gh(*args, stdin=json.dumps(self.branch_commit_input(field, CANARY))))
        clean = json.dumps(self.branch_commit_input()) + "\n"
        result = self.gh(*args, stdin=clean)
        self.sent(result, *args)
        self.assertEqual(result.stdout, clean)

    def test_graphql_branch_commit_checks_decoded_addition_contents(self) -> None:
        args = ("api", "graphql", "--input=-")
        folded = folded_base64(CANARY)
        with self.subTest(form="nested variables"):
            self.found(self.gh(*args, stdin=json.dumps(self.branch_commit_input("contents", folded))))
        for form in ("inline", "field", "default"):
            with self.subTest(form=form):
                header = {
                    "inline": "mutation",
                    "field": "mutation($contents:Base64String!)",
                    "default": f"mutation($contents:Base64String!={json.dumps(folded)})",
                }[form]
                value = json.dumps(folded) if form == "inline" else "$contents"
                query = (header + ' { createCommitOnBranch(input:{branch:{repositoryNameWithOwner:"' + REPO +
                         '",branchName:"main"},expectedHeadOid:"' + "0" * 40 +
                         '",message:{headline:"Clean title"},fileChanges:{additions:[{path:"file.txt",contents:' +
                         value + '}]}}) { commit { oid } } }')
                argv = ("api", "graphql", "-f", f"query={query}")
                self.found(self.gh(*argv, *(("-f", f"contents={folded}") if form == "field" else ())))

    def test_base64_writes_require_decoding(self) -> None:
        content = folded_base64(CANARY)
        cases = (
            ("PUT", f"repos/{REPO}/contents/note.txt", {"message": "Clean text", "content": content}),
            ("POST", f"repos/{REPO}/git/blobs", {"encoding": "base64", "content": content}),
            ("POST", "graphql", self.branch_commit_input("contents", content)),
        )
        for method, endpoint, payload in cases:
            with self.subTest(endpoint=endpoint):
                self.found(self.gh("api", endpoint, "-X", method, "--input=-", stdin=json.dumps(payload)))

    def test_graphql_branch_commit_resolves_repository_from_a_ref_id(self) -> None:
        args = ("api", "graphql", "--input=-")
        body = json.dumps(self.branch_commit_input("body", CANARY, ref_id="REF_outside"))
        lookup = json.dumps({"data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}}]}})
        result = self.gh(*args, stdin=body, GRAPHQL_LOOKUP=lookup)
        self.sent(result, *args)
        self.assertEqual(result.stdout, body)
        request = self.calls.with_suffix(".lookup").read_bytes()
        self.assertIn(b"... on Ref { repository { nameWithOwner } }", request)
        self.assertIn(b"ids[]=REF_outside", request)
        self.assertNotIn(CANARY.encode(), request)

    def test_outside_comment_cannot_mask_branch_commit_target(self) -> None:
        args = ("api", "graphql", "--input=-")
        lookup = json.dumps({"data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}}]}})
        for repo in (REPO, "sJaWhAr/LeGiOn", "other/project"):
            with self.subTest(repo=repo):
                payload = self.branch_commit_input("contents", folded_base64(CANARY), repo=repo)
                payload["query"] = (
                    'mutation($input:CreateCommitOnBranchInput!) { createCommitOnBranch(input:$input) { commit { oid } }'
                    ' addComment(input:{subjectId:"I_outside",body:"Clean text"}) { clientMutationId } }'
                )
                body = json.dumps(payload)
                result = self.gh(*args, stdin=body, GRAPHQL_LOOKUP=lookup)
                if repo.lower() in {REPO, "sjawhar/legion"}:
                    self.found(result)
                else:
                    self.sent(result, *args)
                    self.assertEqual(result.stdout, body)

    def test_outside_comment_cannot_prove_an_unresolved_mutation_target(self) -> None:
        query = (
            f'mutation {{ createRepository(input:{{name:"example",description:"{CANARY}",visibility:PUBLIC}})'
            ' { clientMutationId } addComment(input:{subjectId:"I_outside",body:"Clean text"}) { clientMutationId } }'
        )
        lookup = json.dumps({"data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}}]}})
        self.found(self.gh("api", "graphql", "-f", f"query={query}", GRAPHQL_LOOKUP=lookup))

    def test_graphql_branch_commit_by_outside_repository_name_passes(self) -> None:
        args = ("api", "graphql", "--input=-")
        body = json.dumps(self.branch_commit_input("contents", folded_base64(CANARY), repo="other/project"))
        result = self.gh(*args, stdin=body)
        self.sent(result, *args)
        self.assertEqual(result.stdout, body)
        self.assertFalse(self.calls.with_suffix(".lookup").exists())

    def test_create_pr_checks_explicit_and_defaulted_repository_ids(self) -> None:
        outside = {"nameWithOwner": "other/project"}
        legion = {"nameWithOwner": REPO}
        env = {
            "GRAPHQL_LOOKUP": json.dumps({"data": {"nodes": [outside]}}),
            "GRAPHQL_LOOKUP_WITH_LEGION": json.dumps({"data": {"nodes": [legion, outside]}}),
        }
        cases = (
            ('ID! = "R_legion"', (), "R_out", False),
            ('ID = "R_legion"', (), "R_out", False),
            ("ID!", ("-f", "r=R_legion"), "R_out", False),
            ("ID", (), "R_out", False),
            ('ID! = "R_legion"', ("-f", "r=R_out"), "R_out", True),
            ('ID! = "R_out"', (), "R_out", True),
            ('ID! = "R_out"', (), "R_legion", False),
        )
        for declaration, supplied, head, outside_only in cases:
            with self.subTest(declaration=declaration, supplied=supplied, head=head):
                query = (f'mutation($r: {declaration}) {{ createPullRequest(input:{{repositoryId:$r,'
                         f'headRepositoryId:"{head}",title:"{CANARY}",baseRefName:"main",headRefName:"x"}})'
                         ' { pullRequest { id } } }')
                args = ("api", "graphql", "-f", f"query={query}", *supplied)
                self.calls.with_suffix(".lookup").unlink(missing_ok=True)
                result = self.gh(*args, **env)
                if outside_only:
                    self.sent(result, *args)
                    self.assertNotIn(b"ids[]=R_legion", self.calls.with_suffix(".lookup").read_bytes())
                else:
                    self.found(result)

    def test_graphql_input_ignores_url_variables_overriding_defaults(self) -> None:
        query = (f'mutation($id: ID = "R_legion") {{ createPullRequest(input:{{repositoryId:$id,'
                 f'title:"{CANARY}",baseRefName:"main",headRefName:"x"}}) {{ pullRequest {{ id }} }} }}')
        request = self.root / "default.json"
        _ = request.write_text(json.dumps({"query": query}))
        args = ("--input", str(request))
        env = {
            "GRAPHQL_LOOKUP": json.dumps({"data": {"nodes": [{"nameWithOwner": "other/project"}]}}),
            "GRAPHQL_LOOKUP_WITH_LEGION": json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}}),
        }
        cases = (
            ("graphql?id=R_out", *args),
            ("graphql", *args, "-f", "id=R_out"),
            # Only the exact endpoint `graphql` wraps CLI fields under variables.
            ("graphql?unused=1", "-f", f"query={query}", "-f", "id=R_out"),
        )
        for tail in cases:
            with self.subTest(argv=tail):
                self.calls.with_suffix(".lookup").unlink(missing_ok=True)
                self.found(self.gh("api", *tail, **env))
                read = self.calls.with_suffix(".lookup").read_bytes()
                self.assertIn(b"ids[]=R_legion", read)
                self.assertNotIn(b"ids[]=R_out", read)
        args = ("api", "graphql?id=R_legion", "-f", f"query={query}", "-f", "variables[id]=R_out")
        self.sent(self.gh(*args, **env), *args)

    def test_graphql_input_ignores_url_operation_name(self) -> None:
        query = (f'mutation M {{ createPullRequest(input:{{repositoryId:"R_legion",title:"{CANARY}",'
                 'baseRefName:"main",headRefName:"x"}) { pullRequest { id } } }')
        request = self.root / "mutation.json"
        _ = request.write_text(json.dumps({"query": query}))
        path = ("--input", str(request))
        override = self.root / "operation"
        _ = override.write_text("Q")
        for tail in (("graphql?operationName=Q", *path), ("graphql", *path, "-f", "operationName=Q"),
                     ("graphql", *path, "-F", f"operationName=@{override}"),
                     ("graphql", "-f", f"query={query}", "-f", "operationName=Q")):
            with self.subTest(argv=tail):
                self.found(self.gh("api", *tail, GRAPHQL_LOOKUP=json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})))

    def test_graphql_input_variable_named_operation_name_is_not_the_selector(self) -> None:
        query = (f'mutation M($operationName: String) {{ createPullRequest(input:{{repositoryId:"R_legion",'
                 f'title:"{CANARY}",body:$operationName,baseRefName:"main",headRefName:"x"}}) {{ pullRequest {{ id }} }} }}')
        body = json.dumps({"query": query, "variables": {"operationName": "Q"}})
        lookup = json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})
        self.found(self.gh("api", "graphql", "--input=-", stdin=body, GRAPHQL_LOOKUP=lookup))
        self.rules.unlink()
        read = json.dumps({"query": f"query Read {{ viewer {{ login }} }} {query}",
                           "operationName": "Read", "variables": {"operationName": "M"}})
        args = ("api", "graphql", "--input=-")
        self.sent(self.gh(*args, stdin=read), *args)

    def test_rest_write_routes_do_not_require_decimal_only_numbers(self) -> None:
        cases = (
            ("PATCH", "issues/42x", "body"),
            ("PATCH", "issues/1.json", "body"),
            ("PATCH", "issues/%2B1", "body"),
            ("PUT", "pulls/1abc/merge", "commit_message"),
        )
        for method, route, field in cases:
            with self.subTest(method=method, route=route):
                self.check_text("api", f"repos/{REPO}/{route}", "-X", method, "-f", prefix=f"{field}=")

    def branch_with_same_named_tag(self, name: str, *, initialize: bool = True) -> None:
        setup = (
            'git init -q --initial-branch="$1" && ' +
            'git -c user.name=Fixture -c user.email=fixture@example.invalid ' +
            'commit --allow-empty --no-gpg-sign -qm Fixture && '
            if initialize else 'git switch -qc "$1" && '
        )
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["/bin/bash", "-ec", setup + 'git tag "$1" && git symbolic-ref --short HEAD && git symbolic-ref HEAD',
             "branch-fixture", name], cwd=self.root, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"heads/{name}", f"refs/heads/{name}"])

    def test_branch_placeholder_uses_full_ref_even_when_tag_has_same_name(self) -> None:
        self.branch_with_same_named_tag(CANARY)
        with self.subTest(location="typed field"):
            self.found(self.gh("api", f"repos/{REPO}/issues/17/comments", "-F", "body={branch}"))
        with self.subTest(location="endpoint path"):
            self.found(self.gh("api", f"repos/{REPO}/contents/{{branch}}.txt", "-XDELETE", "-f", "message=Clean"))
        with self.subTest(location="raw field is literal"):
            args = ("api", f"repos/{REPO}/issues/17/comments", "-f", "body={branch}")
            self.sent(self.gh(*args), *args)
        self.branch_with_same_named_tag("clean-branch", initialize=False)
        args = ("api", f"repos/{REPO}/issues/17/comments", "-F")
        clean = self.gh(*args, "body=:branch")
        self.sent_file(clean, *args, prefix="body=@", body="clean-branch")
        endpoint = f"repos/{REPO}/contents/{{branch}}.txt"
        args = ("api", endpoint, "-XDELETE", "-f", "message=Clean")
        self.sent(self.gh(*args), "api", endpoint.replace("{branch}", "clean-branch"), *args[2:])

    def test_branch_placeholder_refuses_an_unavailable_branch(self) -> None:
        args = ("api", f"repos/{REPO}/issues/17/comments", "-F", "body={branch}")
        with self.subTest(context="outside a git checkout"):
            self.refused(self.gh(*args))
        with self.subTest(context="GH_REPO overrides repository context"):
            self.branch_with_same_named_tag("working-branch")
            self.refused(self.gh(*args, GH_REPO=REPO))
        with self.subTest(value="colon prefix is not a placeholder"):
            literal = (*args[:-1], "body=:branches")
            self.sent(self.gh(*literal, GH_REPO=REPO), *literal)

    def test_graphql_checks_branch_placeholders_inside_id_lists(self) -> None:
        self.branch_with_same_named_tag("R_legion")
        query = (f'mutation($ids:[ID!]!) {{ updateIssue(input:{{id:"I_out",assigneeIds:$ids,body:"{CANARY}"}})'
                 ' { issue { id } } }')
        inline = query.replace("($ids:[ID!]!)", "").replace("assigneeIds:$ids", 'assigneeIds:["{branch}"]')
        nodes = json.dumps({"data": {"nodes": [{"repository": {"nameWithOwner": "other/project"}},
                                               {"nameWithOwner": REPO}]}})
        cases = (("-f", f"query={query}", "-F", "ids[]=:branch"), ("-F", f"query={inline}"))
        for args in cases:
            with self.subTest(args=args):
                self.found(self.gh("api", "graphql", *args, GRAPHQL_LOOKUP=nodes))
                read = self.calls.with_suffix(".lookup").read_bytes()
                self.assertIn(b"ids[]=R_legion", read)
                self.assertNotIn(b"ids[]=:branch", read)
                self.assertNotIn(b"ids[]={branch}", read)

    def test_api_owner_and_repo_placeholders_follow_remote_priority(self) -> None:
        setup = ('git init -q && git remote add origin https://github.com/other/project.git && '
                 + f'git remote add upstream https://github.com/{REPO}.git && '
                 + 'git config remote.origin.gh-resolved base')
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["/bin/bash", "-ec", setup], cwd=self.root, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.found(self.gh("api", "repos/{owner}/{repo}/issues/17/comments", "-f", f"body={CANARY}"))

    def test_api_repo_placeholders_skip_remote_urls_with_extra_path_segments(self) -> None:
        setup = ('git init -q && '
                 + f'git remote add origin https://github.com/{REPO}.git && '
                 + 'git remote add upstream https://github.com/other/project/tree/main')
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["/bin/bash", "-ec", setup], cwd=self.root, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.found(self.gh("api", "repos/{owner}/{repo}/issues/17/comments", "-f", f"body={CANARY}"))

    def test_outside_api_endpoint_cannot_change_repositories_at_launch(self) -> None:
        self.rules.unlink()
        args = ("api", "repos/{owner}/{repo}/issues/17/comments", "-F")
        outside_endpoint = "repos/other/project/issues/17/comments"
        setup = 'git init -q && git remote add origin https://github.com/other/project'
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["/bin/bash", "-ec", setup], cwd=self.root, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.gh(*args, f"body={CANARY} {{repo}}", MUTATE_REMOTE=f"https://github.com/{REPO}")
        self.assertEqual(self.calls.with_suffix(".endpoint").read_text(), outside_endpoint)
        self.sent_file(result, "api", outside_endpoint, "-F", prefix="body=@", body=f"{CANARY} project")

    def test_graphql_still_scans_url_text_against_the_body_target(self) -> None:
        query = ('mutation { createPullRequest(input:{repositoryId:"R_legion",title:"Clean text",'
                 'baseRefName:"main",headRefName:"x"}) { pullRequest { id } } }')
        lookup = json.dumps({"data": {"nodes": [{"nameWithOwner": REPO}]}})
        self.found(self.gh("api", f"graphql?unused={CANARY}", "--input=-",
                           stdin=json.dumps({"query": query}), GRAPHQL_LOOKUP=lookup))

    def branch_commit_input(self, field: str = "", value: str = "", *, ref_id: str = "",
                            repo: str = REPO) -> dict[str, object]:
        return {
            "query": "mutation($input:CreateCommitOnBranchInput!) { createCommitOnBranch(input:$input) { commit { oid } } }",
            "variables": {"input": {
                "branch": {"id": ref_id} if ref_id else {"repositoryNameWithOwner": repo, "branchName": "main"},
                "expectedHeadOid": "0" * 40,
                "message": {"headline": value if field == "headline" else "Clean title",
                            "body": value if field == "body" else "Clean text"},
                "fileChanges": {
                    "additions": [{"path": value if field == "addition path" else "file.txt",
                                   "contents": value if field == "contents" else "Q2xlYW4gdGV4dA=="}],
                    "deletions": [{"path": value if field == "deletion path" else "old.txt"}],
                },
            }},
        }

    def test_malformed_url_is_left_to_gh(self) -> None:
        for args in (("api", "https://[bad", "-f", f"body={CANARY}"),
                     ("pr", "comment", "https://[bad", "-R", "other/project", "-b", CANARY)):
            with self.subTest(args=args):
                self.sent(self.gh(*args), *args)

    def test_current_git_remote_selects_legion(self) -> None:
        init: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["/bin/bash", "-ec", "git init -q && git remote add origin git@github.com:sjawhar/legion.git"],
            cwd=self.root, env=self.env,
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        self.found(self.gh("pr", "comment", "17", "-b", CANARY))


if __name__ == "__main__":
    _ = unittest.main()
