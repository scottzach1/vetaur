import io
import os
import sys
import unittest
from unittest import mock

from vetaur import terminal
from vetaur.model import Finding, Level, Review


class Screen(io.StringIO):
    def isatty(self) -> bool:
        return True


class Output(unittest.TestCase):
    def setUp(self) -> None:
        self.screen = Screen()
        for patch in (mock.patch.object(sys, "stdout", self.screen), mock.patch.dict(os.environ)):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("NO_COLOR", None)

    def test_colour_only_on_a_terminal_that_wants_it(self) -> None:
        terminal.say("a", terminal.RED)
        self.assertEqual(self.screen.getvalue(), "\x1b[1;31ma\x1b[m\n")
        os.environ["NO_COLOR"] = "1"
        terminal.say("b", terminal.RED)
        self.assertTrue(self.screen.getvalue().endswith("\nb\n"))
        with mock.patch.object(sys, "stdout", io.StringIO()) as file:
            terminal.say("c", terminal.RED)
            self.assertEqual(file.getvalue(), "c\n")

    def test_long_text_is_cut(self) -> None:
        finding = Finding("model", Level.ASK, "x" * 5000, None, "x" * 5000, "x" * 5000)
        terminal.show((), Review("x" * 5000, True, (finding,)))
        lines = self.screen.getvalue().splitlines()
        self.assertEqual(sum("x" * 1000 + "..." in line for line in lines), 4)
        self.assertNotIn("x" * 1001, self.screen.getvalue())
