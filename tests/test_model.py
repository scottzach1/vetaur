import itertools
import unittest

from vetaur.model import Finding, Level, Review, as_bool, as_object, decide, load_json


def finding(level: Level) -> Finding:
    return Finding("fact", level, "code", None, "", "")


class Decide(unittest.TestCase):
    def test_highest_level_wins_from_either_side(self) -> None:
        for fact, model in itertools.product(Level, Level):
            with self.subTest(fact=fact, model=model):
                review = Review("", True, (finding(model),))
                self.assertEqual(decide([finding(fact)], review), max(fact, model))

    def test_nothing_found_passes(self) -> None:
        self.assertEqual(decide([], Review("", True, ())), Level.NOTE)

    def test_incomplete_review_asks_at_least(self) -> None:
        self.assertEqual(decide([], Review("", False, ())), Level.ASK)
        self.assertEqual(decide([finding(Level.BLOCK)], Review("", False, ())), Level.BLOCK)


class Json(unittest.TestCase):
    def test_refuses_ambiguous_or_invalid_input(self) -> None:
        for text in (
            '{"level": "block", "level": "note"}',
            '[{"a": {"b": 1, "b": 2}}]',
            '{"a": NaN}',
            "[" * 200_000,
            '{"a": 1} {"a": 2}',
            "",
        ):
            with self.subTest(text=text[:40]), self.assertRaises(ValueError):
                load_json(text)

    def test_object_needs_exact_keys(self) -> None:
        self.assertEqual(as_object({"a": 1}, "a"), {"a": 1})
        values: tuple[object, ...] = ({"a": 1, "b": 2}, {}, {"A": 1}, [], None)
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                as_object(value, "a")

    def test_number_is_not_a_boolean(self) -> None:
        with self.assertRaises(ValueError):
            as_bool(1)
