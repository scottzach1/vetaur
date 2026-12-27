import io
import json

from tests.test_upstream import UpstreamCase
from vetaur import tools
from vetaur.tools import Part, Tools


class Reading(UpstreamCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("a", b"one\n\xe2\x80\xae\x1b[2J\n")
        self.write("big", b"line\n" * 19_000)
        self.write("tool", b"\0\0")
        self.release()
        repository, old, new = self.fetch()
        changes = {c.path: c for c in repository.changes(old, new)}
        self.part = Part(repository, old, new, changes)
        self.seen: list[tuple[int, str]] = []
        self.tools = self.make(10**6)

    def make(self, allowance: int) -> Tools:
        return Tools([self.part], allowance, lambda *key: self.seen.append(key))

    def call(self, name: str, **arguments: object) -> str:
        return self.tools.call(name, arguments)

    def test_shows_changes_with_hidden_characters_escaped(self) -> None:
        text = self.call("read_change", path="a")
        self.assertIn("+one\n+<U+202E><U+001B>[2J\n", text)
        self.assertEqual(self.seen, [(1, "a")])

    def test_a_change_counts_when_every_page_was_read(self) -> None:
        self.assertIn("(page 1 of 3)", self.call("read_change", path="big"))
        self.call("read_change", path="big", page=2)
        self.assertEqual(self.seen, [])
        self.call("read_change", path="big", page=3)
        self.assertEqual(self.seen, [(1, "big")])

    def test_reads_files_of_both_versions(self) -> None:
        self.assertIn("pkgname=demo", self.call("read_file", path="PKGBUILD", version="old"))
        self.assertIn("no such file", self.call("read_file", path="a", version="old"))
        self.assertIn("binary", self.call("read_file", path="tool"))
        self.assertEqual(self.call("list_files", start="b"), "big")

    def test_searches(self) -> None:
        self.assertEqual(self.call("search", text="pkgname="), "PKGBUILD:1:pkgname=demo")
        self.assertEqual(self.call("search", text="^pkg.*o$", regex=True).count("\n"), 0)
        self.assertEqual(self.call("search", text="^pkg.*o$"), "Nothing was found.")
        self.assertIn("and 18800 more", self.call("search", text="line"))
        # Never an option for Git.
        self.assertEqual(self.call("search", text="--open-files-in-pager=x"), "Nothing was found.")

    def test_shows_commits(self) -> None:
        self.assertIn("release v2", self.call("log"))
        self.assertIn("+one", self.call("show_commit", commit=self.part.new[:12]))
        for bad in ("HEAD", "--output=x", "-", ""):
            self.assertIn("did not work", self.call("show_commit", commit=bad))

    def test_a_strange_name_can_be_read_as_it_is_shown(self) -> None:
        self.write("a\tb", b"curl\n")
        self.write("a<U+0009>b", b"harmless\n")
        self.release()
        repository, _, new = self.fetch()
        self.part = Part(repository, None, new, {})
        self.tools = self.make(1000)
        name = self.call("list_files", start="a<U+0009>")
        self.assertEqual(name, "a<U+0009>b")
        self.assertEqual(self.call("read_file", path=name), "curl\n")

    def test_nothing_outside_the_source_can_be_read(self) -> None:
        for path in ("/etc/passwd", "../demo/a", "/proc/self/environ", ".git/config"):
            self.assertIn("no such file", self.call("read_file", path=path))

    def test_answers_a_bad_call(self) -> None:
        calls: tuple[tuple[str, dict[str, object]], ...] = (
            ("read_file", {}),
            ("read_file", {"path": 3}),
            ("read_file", {"path": "a\0"}),
            ("read_file", {"path": "a", "page": 9}),
            ("read_file", {"path": "a", "page": True}),
            ("read_file", {"path": "a", "source": 2}),
            ("read_change", {"path": "PKGBUILD"}),
        )
        for name, arguments in calls:
            with self.subTest(name, **arguments):
                self.assertIn("did not work", self.tools.call(name, arguments))
        self.assertEqual(self.call("bash", command="id"), "There is no such tool.")

    def test_reading_is_limited(self) -> None:
        self.tools = self.make(10)
        self.assertIn("+one", self.call("read_change", path="a"))
        self.assertEqual(self.call("read_change", path="big"), tools.SPENT)

    def test_speaks_the_protocol(self) -> None:
        (self.temp / "job").write_text(tools.dump([self.part], 1000))
        messages: list[dict[str, object]] = [
            {"id": 0, "method": "server/discover"},
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "x"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {
                "id": "3",
                "method": "tools/call",
                "params": {"name": "read_change", "arguments": {"path": "a"}},
            },
        ]
        out = io.StringIO()
        tools.serve(self.temp, io.StringIO("\n".join(map(json.dumps, messages))), out)
        first, start, listed, called = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first["error"]["code"], -32601)
        self.assertEqual(start["result"]["protocolVersion"], "x")
        names = {tool["name"] for tool in listed["result"]["tools"]}
        for name in names:
            self.assertNotEqual(self.call(name), "There is no such tool.")
        self.assertEqual((called["id"], len(names)), ("3", 6))
        self.assertIn("+one", called["result"]["content"][0]["text"])
        self.assertEqual(tools.read_seen(self.temp), {(1, "a")})
