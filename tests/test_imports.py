import ast
import sys
import unittest
from pathlib import Path


class Imports(unittest.TestCase):
    def test_only_the_standard_library(self) -> None:
        files = list((Path(__file__).parent.parent / "vetaur").glob("**/*.py"))
        self.assertTrue(files)
        for file in files:
            for node in ast.walk(ast.parse(file.read_text())):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    names = [node.module or ""]
                for name in names:
                    top = name.partition(".")[0]
                    with self.subTest(file=file.name, module=name):
                        self.assertIn(top, sys.stdlib_module_names | {"vetaur"})
