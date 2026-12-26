import json
import os
import stat
from unittest import mock

from tests.helpers import TempCase, snapshot
from vetaur import state
from vetaur.model import Finding, Level, Review, StateError
from vetaur.state import State

ASK = Finding("model", Level.ASK, "odd", "PKGBUILD", "x=1", "why")
FACT = Finding("fact", Level.NOTE, "checksum-skipped", None, "SKIP", "")
REVIEW = Review("fine", True, (ASK,))


class Store(TempCase):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.dict(os.environ, XDG_STATE_HOME=str(self.temp / "state"))
        patch.start()
        self.addCleanup(patch.stop)
        self.file = self.temp / "state/vetaur/demo.json"

    def test_missing_state_is_empty(self) -> None:
        self.assertEqual(state.load("demo"), State())

    def test_approval_round_trip(self) -> None:
        package = snapshot({"PKGBUILD": b"\xff\0\n", "odd\udce9\n": b""})
        for maintainers in (("a", "b"), (), None):
            with self.subTest(maintainers=maintainers):
                saved = state.approve(package, REVIEW, (FACT,), maintainers)
                state.save("demo", saved)
                self.assertEqual(state.load("demo"), saved)
        assert saved.approved
        self.assertEqual(saved.approved.findings, (FACT, ASK))

    def test_files_are_private_and_nothing_is_left_behind(self) -> None:
        state.save("demo", State())
        state.save("demo", State())
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_review_is_reused_until_files_or_policy_change(self) -> None:
        package = snapshot({"PKGBUILD": b"1"})
        state.save("demo", State().with_review(package, "p1", REVIEW))
        loaded = state.load("demo")
        self.assertEqual(loaded.review_for(package, "p1"), REVIEW)
        self.assertIsNone(loaded.review_for(package, "p2"))
        self.assertIsNone(loaded.review_for(snapshot({"PKGBUILD": b"2"}), "p1"))

    def test_undecided_review_keeps_the_baseline(self) -> None:
        old, new = snapshot({"PKGBUILD": b"1"}), snapshot({"PKGBUILD": b"2"})
        approved = state.approve(old, REVIEW, (), None)
        self.assertEqual(approved.with_review(new, "p", REVIEW).approved, approved.approved)

    def test_forget(self) -> None:
        state.save("demo", State())
        self.assertTrue(state.forget("demo"))
        self.assertFalse(state.forget("demo"))

    def test_damaged_state_is_an_error_not_a_fresh_start(self) -> None:
        state.save("demo", state.approve(snapshot({"PKGBUILD": b"1"}), REVIEW, (), None))
        good = self.file.read_text()
        for name, text in {
            "empty": "",
            "cut short": good[:-20],
            "other version": good.replace('"version": 1', '"version": 2'),
            "changed content": good.replace("MQ==", "Mg=="),
            "bad base64": good.replace("MQ==", "M"),
            "odd base64": good.replace("MQ==", "M!Q=="),
            "bad level": good.replace('"ASK"', '"FINE"'),
            "bad source": good.replace('"model"', '"user"'),
            "missing key": json.dumps({"version": 1, "approved": None}),
        }.items():
            with self.subTest(name):
                self.assertNotEqual(text, good)
                self.file.write_text(text)
                with self.assertRaisesRegex(StateError, "damaged"):
                    state.load("demo")

    def test_unreadable_state_is_an_error(self) -> None:
        self.file.mkdir(parents=True)
        with self.assertRaisesRegex(StateError, "cannot read"):
            state.load("demo")
        with self.assertRaisesRegex(StateError, "cannot write"):
            state.save("demo", State())
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_names_cannot_leave_the_directory(self) -> None:
        for name in ("../demo", "/etc/passwd", "", ".", "a/b", "demo\n"):
            with self.subTest(name=name), self.assertRaises(StateError):
                state.load(name)

    def test_only_stores_the_aur_package_itself(self) -> None:
        other = state.approve(snapshot({}, "other"), REVIEW, (), None)
        with self.assertRaises(StateError):
            state.save("demo", other)

    def test_nothing_is_stored_for_other_packages(self) -> None:
        package = snapshot({}, is_aur=False)
        with self.assertRaises(StateError):
            state.approve(package, REVIEW, (), None)
        with self.assertRaises(StateError):
            State().with_review(package, "p", REVIEW)

    def test_ignores_relative_state_directory(self) -> None:
        # The working directory is the hostile package.
        with mock.patch.dict(os.environ, XDG_STATE_HOME=".", HOME=str(self.temp)):
            state.save("demo", State())
        self.assertTrue((self.temp / ".local/state/vetaur/demo.json").exists())
