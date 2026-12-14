"""Making a FLAC file from a finished WAV, as the helper process does (needs bin/ffmpeg)."""

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from spotify_capture import lengths, spotify_api
from spotify_capture.config import PROJECT_DIR, Config, Credentials
from spotify_capture.files import shown
from spotify_capture.flac import run_job
from spotify_capture.track import TrackInfo
from tests.fake_web import FakeWeb
from tests.test_spotify_api import ANSWER, SONG_ID, TOKEN

FFMPEG = PROJECT_DIR / "bin" / "ffmpeg"
FFPROBE = PROJECT_DIR / "bin" / "ffprobe"
SONG = TrackInfo(title="Song", artists=("Band",), album="Album", track_number=3,
                 url=f"https://open.spotify.com/track/{SONG_ID}")


def run(*args: str) -> bytes:
    return subprocess.run(args, capture_output=True, check=True).stdout


@unittest.skipUnless(FFMPEG.exists() and FFPROBE.exists(), "needs bin/ffmpeg and bin/ffprobe")
class RunJobTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.captures, self.out = root / "captures", root / "out"
        self.captures.mkdir()
        self.out.mkdir()
        self.wav = self.captures / "Band - Song.wav"
        run(str(FFMPEG), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=d=2:r=44100:a=0.5",
            "-ac", "2", "-c:a", "pcm_s24le", str(self.wav))
        self.audio = self.decode(self.wav)
        self.config = Config(project_dir=root, captures_dir=self.captures, output_dir=self.out,
                             ffmpeg=str(FFMPEG), credentials=None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def job(self, track: TrackInfo, **more: object) -> Path:
        job = self.captures / f"{self.wav.name}.job"
        job.write_text(json.dumps({"wav": str(self.wav), "out": str(self.out), "track": track.to_dict(), **more}))
        return job

    def decode(self, path: Path) -> bytes:
        return run(str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(path), "-f", "s24le", "-")

    def probe(self, path: Path) -> dict[str, Any]:
        return json.loads(run(str(FFPROBE), "-v", "error", "-show_entries", "format_tags:stream=codec_type",
                              "-of", "json", str(path)))

    def test_lossless_with_tags(self) -> None:
        code, message = run_job(self.job(SONG), self.config)
        flac = self.out / "Band - Song.flac"
        self.assertEqual((code, message), (0, f"Saved: {flac}  (without cover)"))
        self.assertEqual(self.decode(flac), self.audio, "the FLAC must hold exactly the WAV's audio")
        self.assertEqual(list(self.captures.iterdir()), [], "WAV and job file are gone")
        tags = {k.lower(): v for k, v in self.probe(flac)["format"]["tags"].items()}
        self.assertEqual((tags["title"], tags["artist"], tags["album"], tags["track"]), ("Song", "Band", "Album", "3"))

    def test_cover(self) -> None:
        cover = self.captures.parent / "cover.jpg"
        run(str(FFMPEG), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=64x64",
            "-frames:v", "1", str(cover))
        with FakeWeb({"/c.jpg": (200, cover.read_bytes())}) as web:
            code, message = run_job(self.job(TrackInfo(title="Song", artists=("Band",), art_url=f"{web.url}/c.jpg")),
                                    self.config)
        flac = self.out / "Band - Song.flac"
        self.assertEqual((code, message), (0, f"Saved: {flac}"))
        picture = run(str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(flac), "-map", "0:v", "-c", "copy",
                      "-f", "image2pipe", "-")
        self.assertEqual(picture, cover.read_bytes())
        self.assertEqual(lengths.seconds_of(flac), 2.0, "the cover comes after the STREAMINFO block")

    def test_all_artists_from_the_web_api(self) -> None:
        routes = {"/token": TOKEN, f"/v1/tracks/{SONG_ID}": (200, json.dumps(ANSWER).encode())}
        with FakeWeb(routes) as web, mock.patch.object(spotify_api, "TOKEN_URL", f"{web.url}/token"), \
                mock.patch.object(spotify_api, "API_URL", f"{web.url}/v1"):
            config = replace(self.config, credentials=Credentials("id", "secret"))
            code, message = run_job(self.job(SONG), config)
        flac = self.out / "Natasa Theodoridou, Nikos Halkousis - Song.flac"
        self.assertEqual((code, message), (0, f"Saved: {flac}  (without cover)"))
        tags = {k.lower(): v for k, v in self.probe(flac)["format"]["tags"].items()}
        self.assertEqual(tags["artist"], "Natasa Theodoridou, Nikos Halkousis")
        self.assertEqual((tags["date"], tags["isrc"]), ("2023-06-02", "GRA012300001"))

    def test_web_api_trouble_keeps_the_apps_info(self) -> None:
        with FakeWeb({"/token": (400, b"{}")}) as web, mock.patch.object(spotify_api, "TOKEN_URL", f"{web.url}/token"):
            config = replace(self.config, credentials=Credentials("id", "wrong"))
            code, message = run_job(self.job(SONG), config)
        self.assertEqual(code, 0)
        self.assertTrue((self.out / "Band - Song.flac").exists())
        self.assertIn("(artists from the Spotify app only: client ID or secret is wrong)", message)

    def test_broken_ffmpeg_keeps_the_wav(self) -> None:
        job = self.job(SONG)
        config = replace(self.config, ffmpeg="/bin/false")
        code, message = run_job(job, config)
        self.assertEqual(code, 1)
        self.assertTrue(message.startswith("Could not make a FLAC of Band - Song (ffmpeg exit code 1)"), message)
        self.assertTrue(self.wav.exists() and job.exists(), "the next start tries again")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_length_check_of_a_whole_song(self) -> None:
        code, message = run_job(self.job(replace(SONG, length=2.0), ran=2.1), self.config)
        flac = self.out / "Band - Song.flac"
        self.assertEqual((code, message), (0, f"Saved: {flac}  (without cover)"))
        self.assertEqual(lengths.seconds_of(flac), 2.0, "the FLAC's STREAMINFO says how long it is")
        self.assertFalse((self.captures / lengths.LOG_NAME).exists())

    def test_length_check_of_a_skipped_song(self) -> None:
        """Noted under the name the FLAC got: with all artists from the Web API, and a number if
        that name was taken."""
        (self.out / "Natasa Theodoridou, Nikos Halkousis - Song.flac").write_bytes(b"an older one")
        routes = {"/token": TOKEN, f"/v1/tracks/{SONG_ID}": (200, json.dumps(ANSWER).encode())}
        with FakeWeb(routes) as web, mock.patch.object(spotify_api, "TOKEN_URL", f"{web.url}/token"), \
                mock.patch.object(spotify_api, "API_URL", f"{web.url}/v1"):
            config = replace(self.config, credentials=Credentials("id", "secret"))
            code, message = run_job(self.job(replace(SONG, length=200.0), ran=2.3), config)
        flac = self.out / "Natasa Theodoridou, Nikos Halkousis - Song (2).flac"
        log = self.captures / lengths.LOG_NAME
        what = "0:02.0 of 3:20.0, 3:18.0 short: only part of it played while recording (skipped?)"
        self.assertEqual((code, message), (0, f"Saved: {flac}  (without cover)\nLength check: {what}. Noted in {shown(log)}."))
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual([line.split("  ", 1)[1] for line in lines], [f"{flac}  {what}  {SONG.url}"])

    def test_length_check_of_an_older_job(self) -> None:
        """A job file from before the length check: no "ran" in it, so no reason given."""
        code, message = run_job(self.job(replace(SONG, length=200.0)), self.config)
        self.assertEqual(code, 0)
        self.assertTrue(message.endswith("\nLength check: 0:02.0 of 3:20.0, 3:18.0 short. Noted in "
                                         f"{shown(self.captures / lengths.LOG_NAME)}."), message)

    def test_job_finished_by_someone_else(self) -> None:
        job = self.job(SONG)
        self.wav.unlink()
        self.assertEqual(run_job(job, self.config), (0, ""))
        self.assertFalse(job.exists())


if __name__ == "__main__":
    unittest.main()
