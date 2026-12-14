"""The length check (is a saved song as long as the song?), the recorder's running time it uses,
and what the log says while a recorder waits for Spotify's stream."""

import logging
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spotify_capture import lengths, pipewire, recording, session
from spotify_capture.files import shown
from spotify_capture.lengths import check, check_unsaved, clock, problem, seconds_of
from spotify_capture.recording import Recording, save_reported
from spotify_capture.session import WAIT_FAST, StreamWait
from spotify_capture.track import TrackInfo
from tests.test_wav_and_files import write_wav

SONG = TrackInfo(title="Song", artists=("Band",), length=200.0, url="https://open.spotify.com/track/abc")
STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"


def flac_head(rate: int, samples: int) -> bytes:
    """The start of a FLAC file: its STREAMINFO block, which holds the sample rate and the number
    of samples (here for 24-bit stereo)."""
    bits = rate << 44 | (2 - 1) << 41 | (24 - 1) << 36 | samples
    return b"fLaC" + bytes([0x80]) + (34).to_bytes(3, "big") + bytes(10) + bits.to_bytes(8, "big") + bytes(16)


class ProblemTest(unittest.TestCase):
    def test_clock(self) -> None:
        self.assertEqual([clock(s) for s in (0, 0.04, 9.95, 59.96, 225.94, 3600)],
                         ["0:00.0", "0:00.0", "0:10.0", "1:00.0", "3:45.9", "60:00.0"])

    def test_as_long_as_the_song(self) -> None:
        for recorded in (198.0, 200.0, 202.0):
            with self.subTest(recorded=recorded):
                self.assertEqual(problem(recorded, 200.0, recorded), "")

    def test_length_unknown(self) -> None:
        self.assertEqual(problem(10.0, 0.0, 10.0), "")

    def test_only_part_of_it_played(self) -> None:
        self.assertEqual(problem(60.0, 200.0, 61.5),
                         "1:00.0 of 3:20.0, 2:20.0 short: only part of it played while recording (skipped?)")

    def test_audio_lost_while_it_played(self) -> None:
        self.assertEqual(problem(150.0, 200.0, 199.0),
                         "2:30.0 of 3:20.0, 0:50.0 short: about 0:49.0 of what played didn't get recorded")

    def test_the_recorders_time_unknown(self) -> None:
        self.assertEqual(problem(60.0, 200.0), "1:00.0 of 3:20.0, 2:20.0 short")

    def test_too_long(self) -> None:
        self.assertEqual(problem(400.0, 200.0, 400.0), "6:40.0 of 3:20.0, 3:20.0 too long (repeated or rewound?)")


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = self.dir / lengths.LOG_NAME

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def lines(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()


class SecondsOfTest(TempDirTest):
    def test_wav(self) -> None:
        path = self.dir / "a.wav"
        write_wav(path, 66150, claimed=0)  # as a crash leaves it: the header says 0
        self.assertAlmostEqual(seconds_of(path) or 0, 1.5)

    def test_flac(self) -> None:
        path = self.dir / "a.flac"
        path.write_bytes(flac_head(44100, 44100 * 225 + 4410) + b"audio")
        self.assertAlmostEqual(seconds_of(path) or 0, 225.1)

    def test_flac_that_does_not_say(self) -> None:
        path = self.dir / "a.flac"
        path.write_bytes(flac_head(44100, 0))
        self.assertIsNone(seconds_of(path))

    def test_neither(self) -> None:
        for name, data in (("empty", b""), ("text", b"hello"), ("short.flac", b"fLaC\x00")):
            with self.subTest(name=name):
                (self.dir / name).write_bytes(data)
                self.assertIsNone(seconds_of(self.dir / name))
        self.assertIsNone(seconds_of(self.dir / "missing.wav"))


class CheckTest(TempDirTest):
    def test_a_whole_song_is_not_noted(self) -> None:
        self.assertEqual(check(self.dir / "Band - Song.flac", 199.0, SONG, 199.5, self.dir), "")
        self.assertFalse(self.log.exists())

    def test_a_short_one_is_noted(self) -> None:
        saved = self.dir / "Band - Song.flac"
        said = check(saved, 60.0, SONG, 60.5, self.dir)
        what = "1:00.0 of 3:20.0, 2:20.0 short: only part of it played while recording (skipped?)"
        self.assertEqual(said, f"Length check: {what}. Noted in {shown(self.log)}.")
        self.assertEqual(len(self.lines()), 1)
        self.assertRegex(self.lines()[0], f"^{STAMP}  {re.escape(f'{shown(saved)}  {what}  {SONG.url}')}$")

    def test_lines_are_added(self) -> None:
        for name in ("a.flac", "b.flac"):
            check(self.dir / name, 60.0, SONG, 60.5, self.dir)
        self.assertEqual([line.split("  ")[1].rpartition("/")[2] for line in self.lines()], ["a.flac", "b.flac"])

    def test_no_link(self) -> None:
        check(self.dir / "a.flac", 60.0, TrackInfo(title="Song", length=200.0), 60.5, self.dir)
        self.assertTrue(self.lines()[0].endswith("(skipped?)"), self.lines())

    def test_the_recorders_time_from_a_job_file(self) -> None:
        """A job file of an older version has no "ran", or anything could be in it."""
        for ran in (None, "60", [60], {"x": 1}):
            with self.subTest(ran=ran):
                self.assertEqual(check(self.dir / "a.flac", 60.0, SONG, ran, self.dir),
                                 f"Length check: 1:00.0 of 3:20.0, 2:20.0 short. Noted in {shown(self.log)}.")

    def test_not_checked(self) -> None:
        self.assertEqual(check(self.dir / "a.flac", 60.0, TrackInfo(length=200.0, is_ad=True), 60.0, self.dir), "")
        self.assertEqual(check(self.dir / "a.flac", None, SONG, 60.0, self.dir), "")
        self.assertFalse(self.log.exists())

    def test_the_log_cannot_be_written(self) -> None:
        self.log.mkdir()
        said = check(self.dir / "a.flac", 60.0, SONG, 60.5, self.dir)
        self.assertRegex(said, r"^Length check: 1:00\.0 of 3:20\.0, .*\(skipped\?\)\. \(Could not note it in .*: "
                               r"\[Errno 21\] Is a directory")


class NothingRecordedTest(TempDirTest):
    def test_it_played_a_while(self) -> None:
        said = check_unsaved("Band - Song", SONG, 35.0, self.dir, under=1.0)
        what = "nothing got recorded, though it played for 0:35.0 (Spotify's audio never came?)"
        self.assertEqual(said, f"Length check, Band - Song: {what}. Noted in {shown(self.log)}.")
        self.assertRegex(self.lines()[0], f"^{STAMP}  {re.escape(f'Band - Song (not saved)  {what}  {SONG.url}')}$")

    def test_skipped_at_once(self) -> None:
        self.assertEqual(check_unsaved("Band - Song", SONG, 3.0, self.dir, under=1.0), "")
        self.assertEqual(check_unsaved("_ad_Band - Song", TrackInfo(is_ad=True), 35.0, self.dir, under=1.0), "")
        self.assertFalse(self.log.exists())


class RecorderTimeTest(TempDirTest):
    """How long a song's pw-record ran: what tells lost audio from a song played only in part."""

    def setUp(self) -> None:
        super().setUp()
        self.record = self.patch(pipewire, "record")
        self.record.return_value.poll.return_value = None  # it runs
        self.now = self.patch(recording.time, "monotonic", return_value=100.0)
        self.song = Recording(SONG, self.dir, "spotify")

    def patch(self, target: object, name: str, **kwargs: object) -> mock.MagicMock:
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def at(self, seconds: float) -> None:
        self.now.return_value = seconds

    def test_all_parts(self) -> None:
        self.song.start(44100)
        self.at(130.0)
        self.song.stop()  # paused after 30 s
        self.at(500.0)
        self.song.start(44100)
        self.at(515.5)
        self.song.stop()
        self.assertEqual(self.song.ran, 45.5)

    def test_a_recorder_that_quit_on_its_own(self) -> None:
        """Until it is noticed, the song plays on without it: that counts too."""
        self.song.start(44100)
        self.record.return_value.poll.return_value = 1
        self.at(110.0)
        self.song.start(44100)  # started again
        self.at(112.0)
        self.song.stop()
        self.assertEqual(self.song.ran, 12.0)

    def test_nothing_recorded_though_it_played(self) -> None:
        self.song.ran = 35.0
        with self.assertLogs("spotify_capture.recording", logging.WARNING) as logs:
            self.assertIsNone(save_reported(self.song))
        said = ("Length check, Band - Song: nothing got recorded, though it played for 0:35.0 (Spotify's audio never "
                f"came?). Noted in {shown(self.log)}.")
        self.assertEqual(logs.output, [f"WARNING:spotify_capture.recording:{said}"])
        self.assertEqual(len(self.lines()), 1)

    def test_skipped_at_once(self) -> None:
        self.song.ran = 0.4
        with self.assertLogs("spotify_capture.recording", logging.INFO) as logs:
            self.assertIsNone(save_reported(self.song))
        self.assertEqual(logs.output, ["INFO:spotify_capture.recording:Not saved, under 1 second long: Band - Song"])
        self.assertFalse(self.log.exists())


class StreamWaitTest(unittest.TestCase):
    """What the log says while a song's recorder waits for Spotify's stream."""

    def setUp(self) -> None:
        patcher = mock.patch.object(session.time, "monotonic", return_value=50.0)
        self.now = patcher.start()
        self.addCleanup(patcher.stop)
        self.wait = StreamWait()

    def at(self, seconds: float) -> None:
        self.now.return_value = seconds

    def test_says_when_it_is_there(self) -> None:
        with self.assertLogs("spotify_capture.session") as logs:
            self.wait.missing(recorder_started=True)
            self.at(50.2)
            self.wait.missing(recorder_started=False)
            self.at(50.4)
            self.wait.found()
        self.assertEqual(logs.output, ["INFO:spotify_capture.session:Spotify stream node not active yet, waiting...",
                                       "INFO:spotify_capture.session:Spotify stream node active now (after 0.4 s)."])
        self.assertFalse(self.wait.waiting)

    def test_says_when_it_takes_long(self) -> None:
        with self.assertLogs("spotify_capture.session") as logs:
            self.wait.missing(recorder_started=True)
            for t in (55.0, 50.0 + WAIT_FAST, 61.0, 70.0):
                self.at(t)
                self.wait.missing(recorder_started=False)
            self.at(72.3)
            self.wait.found()
        self.assertEqual([line.split(":", 2)[2] for line in logs.output], [
            "Spotify stream node not active yet, waiting...",
            "Spotify stream node still not active after 10 s. Is Spotify playing on another device? Still waiting...",
            "Spotify stream node active now (after 22.3 s).",
        ])

    def test_a_wait_it_did_not_mention(self) -> None:
        """The stream went away while the recorder ran (Spotify made a new one): it is left alone."""
        with self.assertNoLogs("spotify_capture.session"):
            self.wait.missing(recorder_started=False)
            self.at(65.0)
            self.wait.missing(recorder_started=False)
            self.wait.found()

    def test_paused_or_another_song(self) -> None:
        with self.assertLogs("spotify_capture.session") as logs:
            self.wait.missing(recorder_started=True)
        self.wait.reset()
        with self.assertNoLogs("spotify_capture.session"):
            self.at(51.0)
            self.wait.found()
        self.assertEqual(len(logs.output), 1)

    def test_looked_for_often_at_first(self) -> None:
        self.assertFalse(self.wait.look_often())
        self.wait.missing(recorder_started=False)
        self.at(50.0 + WAIT_FAST - 0.1)
        self.assertTrue(self.wait.look_often())
        self.at(50.0 + WAIT_FAST)
        self.assertFalse(self.wait.look_often())


if __name__ == "__main__":
    unittest.main()
