import os
from unittest import mock

from tests.cli_case import CliCase
from vetaur.config import Config, ConfigError, load_config


class Configuration(CliCase):
    def load(self, text: str) -> Config:
        path = self.temp / ".config/vetaur/config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        # A relative directory would be inside the package.
        with mock.patch.dict(os.environ, HOME=str(self.temp), XDG_CONFIG_HOME="."):
            return load_config()

    def test_defaults_and_values(self) -> None:
        self.assertEqual(self.load(""), Config("opus", "medium"))
        config = self.load('model = "claude-opus-5-6"\neffort = "high"\n')
        self.assertEqual(config, Config("claude-opus-5-6", "high"))

    def test_mistakes_are_errors(self) -> None:
        for text in (
            'modle = "opus"',
            "model = 1",
            'model = "--dangerously-skip-permissions"',
            'model = ""',
            'effort = "none"',
            "effort = []",
            "model",
        ):
            with self.subTest(text=text), self.assertRaises(ConfigError):
                self.load(text)
        self.assertEqual(self.run_cli()[0], 3)
