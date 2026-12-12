"""config.toml and credentials.toml."""

import tempfile
import unittest
from pathlib import Path

from spotify_capture.config import Config, ConfigError, Credentials, load_config


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def load(self) -> Config:
        return load_config(project_dir=self.dir, environ={})

    def test_defaults_without_files(self) -> None:
        config = self.load()
        self.assertEqual(config.output_dir, self.dir / "captures")
        self.assertEqual(config.captures_dir, self.dir / "captures")
        self.assertIsNone(config.credentials)
        self.assertEqual(config.target, "spotify")

    def test_output_dir(self) -> None:
        for setting, folder in [
            ("music", self.dir / "music"),
            (f"{self.dir}/My Music", self.dir / "My Music"),
            ("~/Muzik", (Path.home() / "Muzik").resolve()),
        ]:
            with self.subTest(setting=setting):
                self.write("config.toml", f'# comment\noutput_dir = "{setting}"\n')
                self.assertEqual(self.load().output_dir, folder)

    def test_mistakes_are_explained(self) -> None:
        for text, expected in [
            ("output_dir = ~/Music\n", "config.toml: Invalid value"),
            ('outputdir = "x"\n', "unknown setting outputdir"),
            ('output_dir = ""\n', "output_dir must be a folder in quotes"),
            ("output_dir = 5\n", "output_dir must be a folder in quotes"),
        ]:
            with self.subTest(text=text):
                self.write("config.toml", text)
                with self.assertRaises(ConfigError) as caught:
                    self.load()
                self.assertIn(expected, str(caught.exception))

    def test_credentials(self) -> None:
        self.write("credentials.toml", 'client_id = " abc "\nclient_secret = "xyz"\n')
        self.assertEqual(self.load().credentials, Credentials("abc", "xyz"))

    def test_half_filled_credentials(self) -> None:
        self.write("credentials.toml", 'client_id = "abc"\nclient_secret = ""\n')
        with self.assertRaises(ConfigError):
            self.load()

    def test_options_and_environment(self) -> None:
        config = load_config(
            project_dir=self.dir, force_volume=True,
            environ={"SPOTIFY_CAPTURE_TARGET": "other", "SPOTIFY_CAPTURE_REROUTE": "1"},
        )
        self.assertEqual((config.force_volume, config.reroute, config.target), (True, True, "other"))
        self.assertTrue(load_config(project_dir=self.dir, reroute=True, environ={}).reroute)
        self.assertFalse(self.load().reroute)


if __name__ == "__main__":
    unittest.main()
