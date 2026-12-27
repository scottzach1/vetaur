import json

from tests.cli_case import CliCase
from tests.test_upstream import URL
from vetaur import deep
from vetaur.model import Level
from vetaur.upstream import Change, rank

# Stands in for Claude, and uses the tools as Claude Code would.
CLAUDE = """#!/usr/bin/python3 -I
import json, subprocess, sys
args = sys.argv[1:]
open({calls!r}, "a").write(json.dumps(args) + "\\n")
open({prompt!r}, "w").write(sys.stdin.read())
if "--mcp-config" in args:
    server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["source"]
    calls = [dict(id=1, method="initialize", params=dict(protocolVersion="1"))]
    for path in {read!r}:
        arguments = dict(name="read_change", arguments=dict(path=path))
        calls.append(dict(id=2, method="tools/call", params=arguments))
    text = "\\n".join(map(json.dumps, calls))
    result = subprocess.run([server["command"], *server["args"]], input=text, capture_output=True,
        text=True, check=True)
    open({tools!r}, "w").write(result.stdout)
print(open({reply!r}).read())
"""


class Deep(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.source = self.temp / "source"
        self.source.mkdir()
        self.git("init", "-q", where=self.source)
        self.commit("one", "a.c", "int a;\n")
        self.git("tag", "v1", where=self.source)
        self.commit("two", "Makefile", "all:\n\ttrue\n")
        self.git("tag", "v2", where=self.source)
        for version in (1, 2):
            self.package(f"git+{URL}.git#tag=v{version}", version)
        self.env["XDG_CACHE_HOME"] = str(self.temp / "cache")
        # Everything that would be fetched comes from this computer.
        config = {
            f"url.file://{self.source}.insteadOf": f"{URL}",
            f"url.file://{self.dir}.insteadOf": "https://aur.archlinux.org/demo.git",
        }
        self.remote = tuple(x for k, v in config.items() for x in ("-c", f"{k}={v}"))
        self.record = self.temp / "state/vetaur/deep/demo.json"
        self.stub(["Makefile"])

    def commit(self, message: str, path: str, text: str) -> None:
        (self.source / path).write_text(text)
        self.git("add", ".", where=self.source)
        self.git("commit", "-q", "-m", message, where=self.source)

    def package(self, source: str, version: int) -> None:
        info = f"pkgbase = demo\n\tpkgver = {version}\n\tpkgrel = 1\n\tsource = {source}\n"
        self.write(".SRCINFO", f"{info}\npkgname = demo\n".encode())
        self.write("PKGBUILD", f"pkgname=demo\npkgver={version}\n".encode())
        self.git("commit", "-q", "-m", f"version {version}")

    def stub(self, read: list[str]) -> None:
        names = {name: str(self.temp / name) for name in ("calls", "prompt", "tools", "reply")}
        (self.temp / "claude").write_text(CLAUDE.format(read=read, **names))

    def command(self, args: tuple[str, ...]) -> list[str]:
        command = super().command(args)
        local = (*self.remote, "-c", "protocol.file.allow=always")
        patch = f"from vetaur import upstream\nupstream.REMOTE += {local!r}\nsys.exit(cli.main"
        command[3] = command[3].replace("sys.exit(cli.main", patch)
        return command

    def prompt(self) -> str:
        return (self.temp / "prompt").read_text()

    def test_reviews_what_changed_upstream(self) -> None:
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 0, output)
        self.assertIn("compared with 1-1, the version before: 1 changed files", output)
        self.assertIn("nothing suspicious found in what was read", output)
        self.assertIn("all changes in 1 of 1 changed files", output)
        prompt = self.prompt()
        self.assertRegex(prompt, r"COMMITS OF SOURCE 1\n\w{12} \S+ Test <test@example.com> two\n")
        self.assertRegex(prompt, r"CHANGE IN SOURCE 1: Makefile\n@@ .*\n\+all:\n")
        self.assertIn("pkgver=2", prompt)
        self.assertIn("DEEP REVIEW of demo 2-1", self.log.read_text())
        self.assertFalse(self.approved(), "it must not approve the packaging")

    def test_claude_gets_only_our_tools(self) -> None:
        self.run_cli("deep", "demo")
        args = json.loads(self.calls.read_text())
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--allowedTools") + 1], "mcp__source")
        self.assertNotIn("--safe-mode", args, "it would turn our tools off")
        for flag in ("--restricted", "--strict-mcp-config", "--max-budget-usd"):
            self.assertIn(flag, args)
        self.assertIn("+all:", (self.temp / "tools").read_text())
        # The next review of the packaging is as strict as ever.
        self.run_cli()
        self.assertIn("--safe-mode", json.loads(self.calls.read_text().splitlines()[-1]))

    def test_says_what_was_not_read(self) -> None:
        self.commit("three", "big.c", "int b;\n" * 20_000)
        self.git("tag", "-f", "v2", where=self.source)
        _, output = self.run_cli("deep", "demo")
        self.assertIn("all changes in 1 of 2 changed files", output)
        self.assertIn("The first of the others: big.c", output)

    def test_the_hook_asks_about_what_was_found(self) -> None:
        self.assertEqual(self.run_cli()[0], 0)
        self.assertTrue(self.approved())
        self.answer_deep("block")
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1)
        self.assertIn("looks DANGEROUS", output)
        self.answer_deep()
        # It was approved before, but that was not known then.
        code, output = self.run_cli(typed=("\n",))
        self.assertEqual(code, 1)
        self.assertIn("code-block", output)
        self.assertRegex(output, r"from your deep review on \d{4}-")
        self.assertEqual(self.run_cli(typed=("demo\n",))[0], 0)
        self.assertEqual(self.run_cli()[0], 0)

    def test_another_version_is_not_blamed(self) -> None:
        self.answer_deep("block")
        self.run_cli("deep", "demo")
        self.answer_deep()
        self.package(f"git+{URL}.git#tag=v2", 3)
        self.assertEqual(self.run_cli()[0], 0)

    def test_forget_also_drops_this(self) -> None:
        self.run_cli("deep", "demo")
        self.assertTrue(self.record.exists())
        self.assertIn("Forgotten.", self.run_cli("forget", "demo")[1])
        self.assertFalse(self.record.exists())

    def test_a_damaged_record_is_not_a_pass(self) -> None:
        self.record.parent.mkdir(parents=True)
        self.record.write_text("{}")
        code, output = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("vetaur forget demo", output)

    def test_a_tag_that_moved_is_asked_about(self) -> None:
        self.run_cli("deep", "demo")
        self.commit("other", "b.c", "int c;\n")
        self.git("tag", "-f", "v2", where=self.source)
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1)
        self.assertIn("ASK   tag-moved", output)

        self.assertIn("compared with what had this name in your last deep review: 1 ch", output)

    def test_a_version_that_is_gone_is_asked_about(self) -> None:
        self.git("tag", "-d", "v1", where=self.source)
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1)
        self.assertIn("ASK   version-gone", output)

    def test_a_build_file_that_cannot_be_read_is_asked_about(self) -> None:
        self.commit("three", "configure", "x" * 1_100_000)
        self.git("tag", "-f", "v2", where=self.source)
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1)
        self.assertIn("ASK   build-unreadable", output)
        self.assertIn("all changes in 1 of 2 changed files", output)

    def test_an_incomplete_review_is_asked_about(self) -> None:
        reply = self.temp / "reply"
        good = reply.read_text()
        reply.write_text(good.replace('"complete": true', '"complete": false'))
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1, output)
        reply.write_text(good)
        code, output = self.run_cli(typed=("\n",))
        self.assertEqual(code, 1)
        self.assertIn("ASK   incomplete", output)

    def test_other_line_ends_do_not_lose_what_was_found(self) -> None:
        self.write(".gitattributes", b"* text=auto eol=crlf\n")
        self.git("commit", "-q", "-m", "attributes")
        self.answer_deep("block")
        self.run_cli("deep", "demo")
        self.answer_deep()
        for path in ("PKGBUILD", ".SRCINFO"):
            (self.dir / path).unlink()
        self.git("checkout", "--", ".")
        self.assertIn(b"\r\n", (self.dir / "PKGBUILD").read_bytes())
        code, output = self.run_cli(typed=("\n",))
        self.assertEqual(code, 1)
        self.assertIn("from your deep review", output)

    def test_a_second_name_for_a_commit_is_remembered(self) -> None:
        raw = "https://raw.githubusercontent.com/o/r/v2/a.c"
        self.package(f"git+{URL}.git\n\tsource = {raw}", 3)
        self.assertEqual(self.run_cli("deep", "demo")[0], 0)
        self.commit("other", "b.c", "int c;\n")
        self.git("tag", "-f", "v2", where=self.source)
        self.assertIn("ASK   tag-moved", self.run_cli("deep", "demo")[1])

    def test_a_branch_that_lost_its_history_is_asked_about(self) -> None:
        self.package(f"git+{URL}.git", 3)
        self.run_cli("deep", "demo")
        record = json.loads(self.record.read_text())
        record["commits"] = dict.fromkeys(record["commits"], "f" * 40)
        self.record.write_text(json.dumps(record))
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 1)
        self.assertIn("ASK   version-gone", output)

    def test_two_versions_of_one_source(self) -> None:
        self.package(f"git+{URL}.git#tag=v2\n\tsource = git+{URL}.git#tag=v1", 3)
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(f"  {URL} refs/tags/v"), 2)

    def test_a_branch_is_compared_with_the_last_deep_review(self) -> None:
        self.package(f"git+{URL}.git", 3)
        _, output = self.run_cli("deep", "demo")
        self.assertIn("compared with nothing, so all of it is new: 2 changed files", output)
        self.commit("later", "c.c", "int d;\n")
        _, output = self.run_cli("deep", "demo")
        self.assertIn("compared with your last deep review: 1 changed files", output)

    def test_a_branch_is_compared_with_what_is_installed(self) -> None:
        commit = self.git("rev-parse", "v1", where=self.source)[:7]
        desc = self.temp / "pacman/demo-1-1/desc"
        desc.write_text(f"%VERSION%\n1.r1.g{commit}-1\n\n%BASE%\ndemo\n")
        self.package(f"git+{URL}.git", 3)
        _, output = self.run_cli("deep", "demo")
        self.assertIn(f"compared with 1.r1.g{commit}-1, which is installed: 1 changed", output)

    def test_sources_without_git_cannot_be_reviewed(self) -> None:
        self.package("https://example.org/tool.deb", 3)
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 2)
        self.assertIn("https://example.org/tool.deb", output)
        self.assertEqual(self.count(), 0)

    def test_failures_are_not_a_pass(self) -> None:
        self.assertEqual(self.run_cli("deep", "../x\x1b")[0], 2)
        self.assertEqual(self.run_cli("deep", "Not-Valid")[0], 2)
        (self.temp / "reply").write_text('{"is_error": true, "subtype": "error_max_budget_usd"}')
        code, output = self.run_cli("deep", "demo")
        self.assertEqual(code, 2)
        self.assertIn("error_max_budget_usd", output)
        self.assertFalse(self.record.exists())
        left = [path.suffix for path in (self.temp / "cache/vetaur").iterdir()]
        self.assertEqual(left, [".git"])

    def test_a_directory_can_be_given(self) -> None:
        self.assertEqual(self.run_cli("deep", ".")[0], 0)
        self.assertTrue(self.record.exists())

    def answer_deep(self, *levels: str) -> None:
        self.answer(*levels)
        self.stub([])


class Order(CliCase):
    def test_what_runs_during_the_build_comes_first(self) -> None:
        for path in ("a/Makefile.am", "build.rs", "m4/x.m4", "configure.ac", ".cargo/config.toml"):
            self.assertEqual(rank(path), 0, path)
        self.assertEqual(deep._rank(Change("docs/a.md", "X", "", "", "docs/a.md")), 0)
        self.assertEqual(rank("src/app.ts"), 1)
        order = [rank(p) for p in ("src/main.c", "tests/a.c", "Cargo.lock", "po/de.po")]
        self.assertEqual(order, [1, 2, 3, 4])

    def test_levels(self) -> None:
        asks = {code for code, (level, _) in deep.RULES.items() if level is Level.ASK}
        archive = {"archive-differs", "archive-checksum"}
        rest = {"tag-moved", "version-gone", "build-unreadable", "incomplete"}
        self.assertEqual(asks, archive | rest)
