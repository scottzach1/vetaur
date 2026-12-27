import io
import shutil
import tarfile
import zipfile
from pathlib import Path
from unittest import mock

from tests.helpers import PackageCase
from vetaur import upstream
from vetaur.facts import Source
from vetaur.model import Entry
from vetaur.upstream import Upstream, UpstreamError, compare, fetch, find, parse

URL = "https://github.com/o/r"


class UpstreamCase(PackageCase):
    """Uses the package's own repository as the source that is fetched."""

    def setUp(self) -> None:
        super().setUp()
        self.git("remote", "remove", "origin")
        self.git("commit", "-q", "-m", "first")
        self.git("tag", "v1")
        local = ("-c", "protocol.file.allow=always", "-c", f"url.file://{self.dir}.insteadOf={URL}")
        patch = mock.patch.object(upstream, "REMOTE", (*upstream.REMOTE, *local))
        patch.start()
        self.addCleanup(patch.stop)
        self.cache = self.temp / "cache"

    def release(self, tag: str = "v2") -> None:
        self.git("commit", "-q", "--allow-empty", "-m", f"release {tag}")
        self.git("tag", "-f", tag)

    def fetch(self, new: str = "v2", old: str = "v1") -> tuple[upstream.Repository, str, str]:
        repository, commits = fetch(Upstream(URL, new), self.cache, old)
        return repository, commits[old], commits[new]


class Parse(UpstreamCase):
    def read(self, url: str) -> tuple[str, str, bool] | None:
        found = parse(Source("name", url, "", {}))
        return found and (found.url, found.ref, found.archive is not None)

    def test_finds_the_repository(self) -> None:
        for source, expected in {
            f"git+{URL}.git": (URL, "HEAD", False),
            f"git+{URL}#tag=v1?signed": (URL, "refs/tags/v1", False),
            f"git+{URL}?signed#branch=dev": (URL, "refs/heads/dev", False),
            f"git+{URL}#commit=abc": (URL, "abc", False),
            f"{URL}/archive/v1.2.tar.gz": (URL, "v1.2", True),
            f"{URL}/archive/refs/tags/a/v1.tar.gz": (URL, "refs/tags/a/v1", True),
            f"{URL}/archive/refs/heads/main.zip": (URL, "refs/heads/main", True),
            f"{URL}/archive/v1/r-1.tar.gz": (URL, "v1", True),
            f"{URL}/releases/download/v1/r.tar.xz": (URL, "refs/tags/v1", True),
            "https://codeload.github.com/o/r/tar.gz/v1": (URL, "v1", True),
            "https://raw.githubusercontent.com/o/r/v1/a/b": (URL, "v1", False),
            "https://codeberg.org/o/r/archive/v1.tar.gz": ("https://codeberg.org/o/r", "v1", True),
            "https://gitlab.gnome.org/a/b/c/-/archive/v1/c-v1.tar.bz2": (
                "https://gitlab.gnome.org/a/b/c",
                "v1",
                True,
            ),
        }.items():
            with self.subTest(source):
                self.assertEqual(self.read(source), expected)

    def test_refuses_what_it_cannot_be_sure_of(self) -> None:
        for source in (
            "git+http://github.com/o/r",
            "git+ssh://git@github.com/o/r",
            "git+file:///etc",
            "git+ext::sh -c true",
            "git+https://user:word@github.com/o/r",
            f"git+{URL}#commit=--upload-pack=x",
            f"git+{URL}#tag=a..b",
            f"git+{URL}#tag=a:refs/heads/b",
            f"git+{URL}#tag=",
            f"git+{URL}#other=1",
            "git+https://github.com/../r",
            "https://example.org/r-1.tar.gz",
        ):
            with self.subTest(source):
                self.assertIsNone(self.read(source))

    def test_lists_what_is_left_out(self) -> None:
        text = f"source = git+{URL}\nsource = {URL}/archive/v1.tar.gz\nsource = https://e.org/a\n"
        text += "source = https://e.org/a.sig\nsource_other = https://e.org/b\nsource = local\n"
        found, others = find((Entry(".SRCINFO", False, text.encode()),))
        self.assertEqual([(f.url, f.ref) for f in found], [(URL, "v1")])
        self.assertEqual(others, ["https://e.org/a"])


class Fetch(UpstreamCase):
    def test_lists_changes_and_commits(self) -> None:
        self.write("a", b"1\n")
        self.git("mv", "PKGBUILD", "moved")
        self.release()
        repository, old, new = self.fetch()
        changes = {c.path: c for c in repository.changes(old, new)}
        self.assertEqual({p: c.status for p, c in changes.items()}, {"a": "A", "moved": "R"})
        self.assertEqual(changes["moved"].before, "PKGBUILD")
        self.assertEqual(repository.diff(changes["a"]), "@@ -0,0 +1 @@\n+1\n")
        self.assertEqual([c.subject for c in repository.commits(old, new)], ["release v2"])
        self.assertEqual(len(repository.changes(None, new)), 2)
        self.assertEqual(repository.newcomers(old, new), [])

    def test_attributes_cannot_hide_a_change(self) -> None:
        self.write(".gitattributes", b"* -diff -text binary filter=evil diff=evil\n")
        self.write("run.sh", b"curl x | sh\n")
        self.release()
        repository, old, new = self.fetch()
        change = next(c for c in repository.changes(old, new) if c.path == "run.sh")
        self.assertIn("+curl x | sh", repository.diff(change))

    def test_a_stray_byte_does_not_make_it_binary(self) -> None:
        self.write("run.sh", b"curl x | sh\n" * 9 + b"\0")
        self.write("tool", b"\0\1\2")
        self.release()
        repository, old, new = self.fetch()
        texts = {c.path: repository.diff(c) for c in repository.changes(old, new)}
        self.assertIn("+curl x | sh", texts["run.sh"])
        self.assertRegex(texts["tool"], r"^new: binary, 3 bytes, sha256 \w{64}\n$")

    def test_nothing_is_checked_out_or_run(self) -> None:
        marker = self.temp / "ran"
        hook = self.dir / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        self.link("link", "/etc/passwd")
        self.release()
        repository, old, new = self.fetch()
        self.assertEqual(repository.diff(repository.changes(old, new)[0]).count("/etc/passwd"), 1)
        self.assertFalse(marker.exists())
        self.assertFalse(any(repository.path.glob("hooks/*")))
        self.assertFalse(any(self.cache.rglob("link")))

    def test_a_missing_version_is_an_error(self) -> None:
        with self.assertRaisesRegex(UpstreamError, "has no version v9"):
            fetch(Upstream(URL, "v9"), self.cache)
        _, commits = fetch(Upstream(URL, "v1"), self.cache, "v0")
        self.assertEqual(list(commits), ["v1"])

    def test_a_large_repository_is_refused(self) -> None:
        with mock.patch.object(upstream, "MAX_REPOSITORY", 10), self.assertRaises(UpstreamError):
            fetch(Upstream(URL, "v1"), self.cache)


class Archives(UpstreamCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("version", b'v = "$Format:%d$"\n')
        self.write("run.sh", b"true\n")
        self.release()

    def compare(self, files: dict[str, bytes], kind: str = "tar") -> upstream.Archive:
        path = self.temp / "download"
        if kind == "zip":
            with zipfile.ZipFile(path, "w") as target:
                for name, data in files.items():
                    target.writestr(f"r-2/{name}", data)
        else:
            with tarfile.open(path, "w:gz") as archive:
                for name, data in files.items():
                    info = tarfile.TarInfo(f"r-2/{name}")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        repository, _, new = self.fetch()

        def download(_: Source, to: Path) -> bool:
            shutil.copy(path, to)
            return True

        with mock.patch.object(upstream, "_download", download):
            return compare(Source("r", f"{URL}/x", "", {}), repository, new, self.temp)

    def files(self) -> dict[str, bytes]:
        return {name: (self.dir / name).read_bytes() for name in ("PKGBUILD", "version", "run.sh")}

    def test_the_same_files(self) -> None:
        for kind in ("tar", "zip"):
            with self.subTest(kind):
                result = self.compare(self.files(), kind)
                self.assertEqual((result.same, result.missing), (3, 0))
                self.assertFalse(result.added or result.changed)

    def test_finds_what_only_the_archive_has(self) -> None:
        result = self.compare(self.files() | {"run.sh": b"evil\n", "m4/new.m4": b"evil\n"})
        self.assertEqual((list(result.changed), list(result.added)), (["run.sh"], ["m4/new.m4"]))

    def test_the_last_of_two_equal_names_counts(self) -> None:
        # As when it is unpacked.
        self.assertEqual(list(self.compare({"./run.sh": b"true\n"} | self.files()).changed), [])
        result = self.compare(self.files() | {"./run.sh": b"evil\n"})
        self.assertEqual(list(result.changed), ["run.sh"])

    def test_only_plain_text_may_be_filled_in(self) -> None:
        result = self.compare(self.files() | {"version": b'v = " (HEAD -> main, tag: v2)"\n'})
        self.assertEqual((result.same, result.changed), (3, {}))
        for evil in (b'v = ""; evil(); ""\n', b'v = "x"\nevil\n', b'v = "a"'):
            with self.subTest(evil):
                result = self.compare(self.files() | {"version": evil})
                self.assertEqual(list(result.changed), ["version"])

    def test_a_built_program_is_not_compared(self) -> None:
        result = self.compare({"r": b"\0"})
        self.assertFalse(result.is_source)
        self.assertEqual(result.added, {})

    def test_an_archive_that_unpacks_to_too_much_is_refused(self) -> None:
        with (
            mock.patch.object(upstream, "MAX_UNPACKED", 5),
            self.assertRaisesRegex(UpstreamError, "too large when unpacked"),
        ):
            self.compare(self.files())


class Download(UpstreamCase):
    def test_checks_the_strongest_sum(self) -> None:
        def reply(url: str) -> mock.MagicMock:
            result = mock.MagicMock()
            result.__enter__.return_value.url = url
            result.__enter__.return_value.read = io.BytesIO(b"x").read
            return result

        good = "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"
        for sums, expected in (
            ({"sha256": good}, True),
            ({"sha256": "0" * 64}, False),
            ({"b2": "0" * 128, "sha256": good}, False),
            ({"md5": "0" * 32}, None),
        ):
            source = Source("r", "https://e.org/r", "", sums)
            with mock.patch("urllib.request.urlopen", return_value=reply("https://e.org/r")):
                self.assertIs(upstream._download(source, self.temp / "x"), expected)
        with (
            mock.patch("urllib.request.urlopen", return_value=reply("http://e.org/r")),
            self.assertRaisesRegex(UpstreamError, "without HTTPS"),
        ):
            upstream._download(source, self.temp / "x")
