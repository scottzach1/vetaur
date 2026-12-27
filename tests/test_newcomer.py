from tests.cli_case import CliCase
from tests.helpers import PKGBUILD


class Newcomer(CliCase):
    def test_explains_a_new_package(self) -> None:
        other = self.clone(
            "other", b"pkgbase = other\npkgname = other\nprovides = tool=2\ndepends = tool\n"
        )
        self.env["PKGBASE"] = "other"

        def run(answer: str) -> tuple[int, str]:
            return self.run_cli("--hook", str(other), typed=(answer,))

        code, output = run("n\n")
        self.assertEqual(code, 1)
        for text in (
            "nothing suspicious found, but it is new here",
            "it is probably one you asked for",
            "On the AUR: maintained by me, first submitted 1971-01-01",
            "7 votes",
            "Do you want this package?",
        ):
            self.assertIn(text, output)
        self.clone("wants", b"pkgname = wants\nmakedepends_x86_64 = tool>=1\n")
        self.clone("ignores", b"pkgname = ignores\noptdepends = tool\n")
        self.assertIn("as a dependency: wants (as tool)\n", run("n\n")[1])
        self.clone("direct", b"pkgname = direct\ndepends = other\n")
        self.assertIn("as a dependency: direct, wants (as tool)\n", run("n\n")[1])
        self.assertEqual(run("y\n")[0], 0)

    def test_neighbours_do_not_mislead(self) -> None:
        other = self.clone("other", b"pkgname = other\nprovides = >=1\nprovides = x \x1b[2K\n")
        self.env["PKGBASE"] = "other"
        # An empty dependency matches nothing, and neither does its own clone.
        self.clone("split", b"pkgname = split\ndepends =\ndepends = x \x1b[2K\n")
        renamed = self.clone("renamed", b"pkgname = other\ndepends = other\n")
        self.set_origin("https://aur.archlinux.org/other", renamed)
        ours = self.clone("ours", b"pkgname = ours\ndepends = other\n")
        self.set_origin("https://example.org/ours", ours)
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertIn("probably one you asked for", output)
        # A clone that cannot be read may well need it, so nothing is claimed.
        (self.dir.parent / "broken/.git").mkdir(parents=True)
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertNotIn("paru's cache", output)
        large = self.clone("large", b"pkgname = large\ndepends = other\n")
        (large / "PKGBUILD").write_bytes(b"x" * 300_000)
        self.git("commit", "-q", "-a", "-m", "x", where=large)
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertIn("as a dependency: large\n", output)
        self.addCleanup(self.dir.parent.chmod, 0o700)
        self.dir.parent.chmod(0o100)
        code, output = self.run_cli("--hook", str(other), typed=("n\n",))
        self.assertEqual(code, 1, output)
        self.assertNotIn("paru's cache", output)

    def test_new_package_with_a_concern_is_not_called_clean(self) -> None:
        other = self.clone("other")
        self.answer("ask")
        self.edit_reply("code-ask", "first-install")
        output = self.run_cli(str(other), typed=("n\n",))[1]
        self.assertNotIn("nothing suspicious", output)
        self.assertIn("Allow it?", output)
        self.answer()
        self.edit_reply("true", "false")
        (other / "PKGBUILD").write_bytes(PKGBUILD + b"#\n")
        self.assertIn("Allow it?", self.run_cli(str(other), typed=("n\n",))[1])
