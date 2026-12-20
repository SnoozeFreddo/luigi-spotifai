"""How much of a song got recorded: how it is measured and noted, and the recorder's running time.
Also what the log says while a recorder waits for Spotify's stream."""

import math
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spotify_capture import lengths, pipewire, recording, session
from spotify_capture.files import shown
from spotify_capture.lengths import (
    LONG,
    PAUSE,
    RUN_ON,
    Span,
    amount,
    clock,
    locate,
    not_saved,
    seconds_of,
    too_long,
)
from spotify_capture.recording import Recording
from spotify_capture.session import WAIT_FAST, StreamWait
from spotify_capture.track import TrackInfo
from tests.test_wav_and_files import write_audio, write_wav

SONG = TrackInfo(title="Song", artists=("Band",), length=200.0, url="https://open.spotify.com/track/abc")
STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"


def flac_head(rate: int, samples: int) -> bytes:
    """The start of a FLAC file: its STREAMINFO block, which holds the sample rate and the number
    of samples (here for 24-bit stereo)."""
    bits = rate << 44 | (2 - 1) << 41 | (24 - 1) << 36 | samples
    return b"fLaC" + bytes([0x80]) + (34).to_bytes(3, "big") + bytes(10) + bits.to_bytes(8, "big") + bytes(16)


class AmountTest(unittest.TestCase):
    def test_clock(self) -> None:
        self.assertEqual([clock(s) for s in (0, 0.9, 59.96, 178.7, 225.94, 3600)],
                         ["0:00", "0:00", "0:59", "2:58", "3:45", "60:00"])

    def test_amount(self) -> None:
        self.assertEqual(amount(178.7, 355.0), "2:58 of 5:55")
        self.assertEqual(amount(0.0, 151.2), "0:00 of 2:31")

    def test_almost_all_of_it(self) -> None:
        """Never '3:20 of 3:20' for a song that isn't whole."""
        self.assertEqual(amount(200.24, 200.96), "3:20.2 of 3:20.9")
        self.assertEqual(amount(199.95, 200.5), "3:19 of 3:20")

    def test_length_unknown(self) -> None:
        self.assertEqual(amount(178.7, 0.0), "2:58 of ?")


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


class NotSavedTest(TempDirTest):
    """A song that isn't saved: the line for length-check.log, and what the console says."""

    def test_noted(self) -> None:
        for recorded, what in ((178.7, "Band - Song  2:58 of 3:20"), (0.0, "Band - Song  0:00 of 3:20")):
            with self.subTest(recorded=recorded):
                self.assertEqual(not_saved("Band - Song", recorded, SONG, 199.0, self.dir), what)
                self.assertRegex(self.lines()[-1], f"^{STAMP}  {re.escape(what)}$")
        self.assertEqual(len(self.lines()), 2)

    def test_skipped_at_once(self) -> None:
        self.assertEqual(not_saved("Band - Song", 2.0, SONG, 3.0, self.dir), "Band - Song  0:02 of 3:20")
        self.assertFalse(self.log.exists(), "not worth a line in the log")

    def test_ad(self) -> None:
        ad = TrackInfo(is_ad=True, length=30.0)
        self.assertEqual(not_saved("_ad_Band - Song", 0.0, ad, 30.0, self.dir), "_ad_Band - Song  0:00 of 0:30")
        self.assertFalse(self.log.exists())

    def test_the_log_cannot_be_written(self) -> None:
        self.log.mkdir()
        said = not_saved("Band - Song", 60.0, SONG, 60.5, self.dir)
        self.assertRegex(said, r"^Band - Song  1:00 of 3:20  \(could not note it in .*: \[Errno 21\] Is a directory")


class TooLongTest(TempDirTest):
    """A song that is saved, but longer than it should be."""

    def test_noted(self) -> None:
        saved = self.dir / "Band - Song.flac"
        what = f"{shown(saved)}  6:40 of 3:20"
        self.assertEqual(too_long(saved, 400.0, SONG, self.dir), what)
        self.assertEqual(len(self.lines()), 1)
        self.assertRegex(self.lines()[0], f"^{STAMP}  {re.escape(what)}$")

    def test_fine(self) -> None:
        for seconds, track in ((200.0, SONG), (202.0, SONG), (198.0, SONG), (None, SONG),
                               (400.0, TrackInfo(length=0.0)), (400.0, TrackInfo(length=200.0, is_ad=True))):
            with self.subTest(seconds=seconds, track=track):
                self.assertEqual(too_long(self.dir / "a.flac", seconds, track, self.dir), "")
        self.assertFalse(self.log.exists())


class LocateTest(TempDirTest):
    """Where a song is in its recording. Usually: the end of the song before, Spotify's pause, the song,
    and what the recorder got in the moments it ran on (part of the next pause)."""

    def span(self, length: float, *files: list[tuple[str, float]], upto: float = math.inf) -> Span:
        paths = []
        for n, pieces in enumerate(files):
            paths.append(self.dir / f"part{n}.wav")
            write_audio(paths[-1], *pieces)
        return locate(paths, length, upto)

    def same(self, got: Span, start: float, end: float, missing: float, heard: float) -> None:
        for name, a, b in zip(("start", "end", "missing", "heard"), got, (start, end, missing, heard)):
            self.assertAlmostEqual(a, b, places=3, msg=f"{name}: {got}")

    def test_usual(self) -> None:
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0), ("silence", 0.3)])
        self.same(got, 0.7, 10.7, -0.3, 10.0)

    def test_the_song_begins_with_silence(self) -> None:
        """Its own silence and the pause look the same: the length tells them apart."""
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE + 0.3), ("sound", 9.7), ("silence", 0.3)])
        self.same(got, 0.7, 10.7, -0.3, 10.0)

    def test_the_song_ends_with_silence(self) -> None:
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 9.2), ("silence", 0.8 + 0.3)])
        self.same(got, 0.7, 10.7, -0.3, 9.2)

    def test_the_recording_begins_in_the_pause(self) -> None:
        got = self.span(10.0, [("silence", 0.3), ("sound", 10.0), ("silence", 0.3)])
        self.same(got, 0.3, 10.3, -0.3, 10.0)

    def test_the_recording_begins_in_the_pause_and_the_song_with_silence(self) -> None:
        """What is left of the pause and the song's own silence look the same: it may start anywhere in there."""
        got = self.span(10.0, [("silence", 0.2 + 0.3), ("sound", 9.7), ("silence", 0.3)])
        self.same(got, 0.2, 10.2, -0.3, 10.0)

    def test_nothing_before_it(self) -> None:
        """The first song, or Spotify's stream was new."""
        got = self.span(10.0, [("sound", 10.0), ("silence", 0.3)])
        self.same(got, 0.0, 10.0, -0.3, 10.0)
        got = self.span(10.0, [("silence", 0.002), ("sound", 10.0), ("silence", 0.3)])
        self.same(got, 0.002, 10.002, -0.3, 10.0)

    def test_more_music_than_spotify_says(self) -> None:
        """It isn't cut off in the middle of a sound."""
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 10.3), ("silence", 0.05)])
        self.same(got, 0.7, 11.0, -0.35, 10.0)

    def test_gapless_playback(self) -> None:
        """No pause: the next song began right away, so it is cut at the length."""
        got = self.span(10.0, [("sound", 10.4)], upto=10.4)
        self.same(got, 0.0, 10.0, -0.4, 10.0)

    def test_paused_in_the_middle_of_a_sound(self) -> None:
        """Paused or stopped, not over: nothing is cut off, it may go on (rewound a little, for one)."""
        got = self.span(10.0, [("sound", 10.4)])
        self.same(got, 0.0, 10.4, -0.4, 10.0)

    def test_longer_than_the_song(self) -> None:
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0 + LONG + 1), ("silence", 0.3)])
        self.same(got, 0.7, 14.0, -3.3, 10.0)

    def test_the_moments_after_it_belong_to_the_next_song(self) -> None:
        pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0), ("silence", 0.4), ("sound", 3.0)]
        got = self.span(10.0, pieces, upto=0.7 + 10.0 + RUN_ON)
        self.same(got, 0.7, 10.7, -0.4, 10.0)

    def test_in_parts(self) -> None:
        """Paused twice: the pause is in the first part, the last sound in the last."""
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 3.0)], [("sound", 4.0)],
                        [("sound", 3.0), ("silence", 0.3)])
        self.same(got, 0.7, 10.7, -0.3, 10.0)

    def test_skipped(self) -> None:
        got = self.span(10.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 6.0), ("silence", 0.4)])
        self.same(got, 0.7, 7.1, 3.6, 6.0)

    def test_nothing_to_hear(self) -> None:
        """A music video: the end of the song before, then only silence."""
        got = self.span(160.0, [("sound", 0.1), ("silence", 8.0)])
        self.assertEqual(got.heard, 0.0)
        got = self.span(10.0, [("sound", 0.1), ("silence", 10.9)])
        self.assertEqual((got.heard, got.missing <= 0), (0.0, True), "as long as the song, but silent")

    def test_sound_of_the_next_song_does_not_count(self) -> None:
        """The sound stopped half way, and the next song began without a pause while the recorder ran
        on: as long as the song, but half of it is silence."""
        pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 5.0), ("silence", 5.0), ("sound", 0.3)]
        got = self.span(10.0, pieces, upto=0.7 + 10.0 + RUN_ON)
        self.assertEqual((round(got.heard, 3), got.missing <= 0), (5.0, True))

    def test_sound_after_its_end_does_not_count(self) -> None:
        """Without knowing when the next song was announced (left by a crash, for one)."""
        pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 5.0), ("silence", 5.0), ("sound", 0.3)]
        self.assertAlmostEqual(self.span(10.0, pieces).heard, 5.0, places=3)

    def test_nothing_heard_before_the_next_song(self) -> None:
        """A music video: then the next song begins without a pause, while the recorder runs on."""
        pieces = [("sound", 0.2), ("silence", PAUSE + 1.5), ("sound", 0.3)]
        got = self.span(5.0, pieces, upto=0.2 + PAUSE + 1.5 + RUN_ON)
        self.assertEqual(got.heard, 0.0)

    def test_skipped_and_the_next_song_began_at_once(self) -> None:
        """Its last moments, after the next song was announced, hold the start of the next song."""
        pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 1.2), ("silence", 0.15), ("silence", 0.1), ("sound", 0.3)]
        got = self.span(2.87, pieces, upto=0.2 + PAUSE + 1.2 + 0.15 + RUN_ON)
        self.assertAlmostEqual(got.heard, 1.2, places=3)

    def test_its_end_comes_after_the_next_song_was_announced(self) -> None:
        """Spotify announces the next song up to 0.3 s early: what comes then without a break is its own."""
        pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0), ("silence", 0.3)]
        got = self.span(10.0, pieces, upto=0.2 + PAUSE + 9.75 + RUN_ON)
        self.same(got, 0.7, 10.7, -0.15, 10.0)

    def test_length_unknown(self) -> None:
        got = self.span(0.0, [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0), ("silence", 0.3)])
        self.same(got, 0.7, 11.0, -11.0 + 0.7, 10.0)

    def test_no_files(self) -> None:
        self.assertEqual(locate([self.dir / "missing.wav"], 10.0), Span(0.0, 0.0, 10.0, 0.0))


class RecorderTimeTest(TempDirTest):
    """How long a song's pw-record ran: so long it played, whatever got recorded."""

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
            "Spotify stream node still not active after 10 s. Still waiting...",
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
