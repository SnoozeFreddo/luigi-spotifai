"""Only whole songs are saved: what becomes of a song that is over, paused, skipped, cut off by
stopping the program or by a crash; how it is cut out of its recording; a recording with nothing to
hear. pw-record is faked: each time it is started, it records what the test says, at once."""

import errno
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from spotify_capture import lengths, pipewire, recording, session, wav
from spotify_capture.config import Config
from spotify_capture.files import new_part
from spotify_capture.lengths import PAUSE, RUN_ON
from spotify_capture.recording import Recording, recover
from spotify_capture.session import Session
from spotify_capture.track import TrackInfo
from tests.test_wav_and_files import write_audio, write_wav

RATE = 44100
SONG = TrackInfo(ref="a", title="Song", artists=("Band",), length=10.0)
NEXT = TrackInfo(ref="b", title="Next", artists=("Band",), length=10.0)
UNKNOWN = replace(SONG, length=0.0)


class ToldSession(Session):
    """A session that is told what plays, instead of asking Spotify. Its FLAC queue is faked: what
    that gets is a finished song."""

    def __init__(self, folder: Path) -> None:
        self.finished: list[str] = []  # the files of the finished songs
        flacs = mock.MagicMock()
        flacs.add.side_effect = self.finish
        config = Config(project_dir=folder, captures_dir=folder, output_dir=folder, ffmpeg=None, credentials=None)
        super().__init__(config, mock.MagicMock(), flacs)

    def finish(self, song: Recording) -> None:
        self.finished += [song.file.name] if song.file else []

    def tell(self, track: TrackInfo, status: str) -> None:
        self._step(track, status)

    def tick(self) -> None:
        """What happens between two polls: the song before is finished once its time is up."""
        self._finish_before()

    def end(self, *, stopped: bool) -> None:
        self._close(cancelled=stopped)


class SongTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = 1000.0
        self.gets = 0.0  # seconds the next pw-record gets ...
        self.pieces: list[tuple[str, float]] = []  # ... or this, made of sound and silence
        self.slept: list[float] = []
        self.patch(recording.time, "monotonic", side_effect=lambda: self.now)
        self.patch(session.time, "sleep", side_effect=self.sleep)
        self.patch(pipewire, "record", side_effect=self.record)
        self.patch(pipewire, "spotify_nodes", return_value=[pipewire.Node(1, 1, "running", RATE)])
        self.patch(pipewire, "get_volume", return_value=(1.0, False))
        self.logs = self.enterContext(self.assertLogs("spotify_capture"))
        self.session = ToldSession(self.dir)

    def patch(self, target: object, name: str, **kwargs: object) -> None:
        patcher = mock.patch.object(target, name, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def record(self, path: Path, _target: str, _rate: int | None) -> mock.MagicMock:
        if self.pieces:
            write_audio(path, *self.pieces)
            self.pieces = []
        else:
            write_wav(path, int(self.gets * RATE))
        process = mock.MagicMock()
        process.poll.return_value = None  # it runs
        return process

    def play(self, track: TrackInfo, seconds: float, *, recorded: float | None = None) -> None:
        """The song plays (on) for so many seconds; all of that gets recorded, if not told otherwise."""
        self.gets = seconds if recorded is None else recorded
        self.session.tell(track, "Playing")
        self.now += seconds
        self.session.tick()

    def pause(self, track: TrackInfo = SONG) -> None:
        self.session.tell(track, "Paused")

    def stop(self) -> None:
        """Ctrl+C"""
        self.session.end(stopped=True)

    @property
    def finished(self) -> list[str]:
        return self.session.finished

    def files(self) -> list[str]:
        return sorted(path.name for path in self.dir.iterdir() if path.name != lengths.LOG_NAME)

    def said(self) -> list[str]:
        return [record.getMessage() for record in self.logs.records]

    def noted(self) -> list[str]:
        """The lines in length-check.log, without the time."""
        log = self.dir / lengths.LOG_NAME
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  ")
        return [line.split("  ", 1)[1] for line in lines]


class OverTest(SongTest):
    """Another song plays: the one before is over."""

    def test_whole(self) -> None:
        self.play(SONG, 9.9)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms", "Band - Song.wav"])
        self.assertEqual(self.noted(), [])

    def test_whole_recordings_differ_a_little(self) -> None:
        """Real ones, recorded to the end, come out no shorter than the song, and up to 0.81 s longer."""
        for n, seconds in enumerate((10.0 - lengths.SHORT, 9.9, 10.81)):
            with self.subTest(seconds=seconds):
                self.play(replace(SONG, ref=f"{n}", title=f"Song {n}"), seconds)
                self.play(replace(NEXT, ref=f"next {n}"), 1.0)
                self.assertEqual(self.finished[-1:], [f"Band - Song {n}.wav"])

    def test_a_second_short_is_not_whole(self) -> None:
        for n, (seconds, what) in enumerate(((9.0, "0:09 of 0:10"), (9.7, "0:09 of 0:10"), (8.0, "0:08 of 0:10"))):
            with self.subTest(seconds=seconds):
                self.play(replace(SONG, ref=f"{n}"), seconds)
                self.play(replace(NEXT, ref=f"next {n}"), 1.0)
                self.assertEqual((self.finished, self.noted()[-1]), ([], f"Band - Song  {what}"))

    def test_shorter_than_the_song(self) -> None:
        self.play(SONG, 7.9)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, [])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms"])
        self.assertEqual(self.noted(), ["Band - Song  0:07 of 0:10"])
        self.assertIn("Not saved: Band - Song  0:07 of 0:10", self.said())

    def test_nothing_got_recorded(self) -> None:
        self.play(SONG, 10.0, recorded=0.0)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, [])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms"])
        self.assertEqual(self.noted(), ["Band - Song  0:00 of 0:10"])
        self.assertIn("Not saved: Band - Song  0:00 of 0:10", self.said())

    def test_audio_got_lost(self) -> None:
        self.play(SONG, 10.0, recorded=2.0)
        self.play(NEXT, 1.0)
        self.assertEqual((self.finished, self.noted()), ([], ["Band - Song  0:02 of 0:10"]))

    def test_skipped_at_once(self) -> None:
        self.play(SONG, 0.5)
        self.play(NEXT, 1.0)
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms"])
        self.assertEqual(self.noted(), [], "skipping through songs doesn't fill the log")
        self.assertIn("Not saved: Band - Song  0:00 of 0:10", self.said())

    def test_under_a_second(self) -> None:
        """No song, even if Spotify doesn't say how long it is, or says it is very short."""
        for n, track in enumerate((UNKNOWN, replace(SONG, ref="c", length=2.0))):
            with self.subTest(length=track.length):
                self.play(track, 0.9)
                self.play(replace(NEXT, ref=f"next {n}"), 0.5)
                self.assertEqual((self.finished, len(self.files())), ([], 1))

    def test_length_unknown(self) -> None:
        """It can't be told whether it is whole, so it is kept."""
        self.play(UNKNOWN, 4.0)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])

    def test_longer_than_the_song(self) -> None:
        self.play(SONG, 15.0)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])

    def test_ads_are_not_judged(self) -> None:
        self.play(replace(SONG, is_ad=True), 4.0)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["_ad_Band - Song.wav"])


class PausedTest(SongTest):
    def test_before_its_end_and_going_on(self) -> None:
        self.play(SONG, 4.0)
        self.pause()
        self.assertEqual(self.files(), ["Band - Song.wav.part1-10000ms"], "no WAV: it isn't whole")
        self.pause()  # the next poll changes nothing
        self.play(SONG, 5.9)
        self.assertEqual(self.files(), ["Band - Song.wav.part1-10000ms", "Band - Song.wav.part2-10000ms"])
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms", "Band - Song.wav"])
        self.assertAlmostEqual(lengths.seconds_of(self.dir / "Band - Song.wav") or 0, 9.9)
        self.assertEqual((self.noted(), self.slept), ([], []))

    def test_before_its_end_then_another_song(self) -> None:
        self.play(SONG, 4.0)
        self.pause()
        self.assertFalse([line for line in self.said() if "aved" in line], "nothing is decided yet")
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, [])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms"])
        self.assertEqual(self.noted(), ["Band - Song  0:04 of 0:10"])

    def test_at_its_end(self) -> None:
        """The end of a playlist: its last moments are recorded, then it is saved right away, so that
        a crash can't take it."""
        self.play(SONG, 9.9)
        self.pause()
        self.assertEqual((self.files(), self.slept), (["Band - Song.wav"], [RUN_ON]))
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])

    def test_length_unknown(self) -> None:
        """It may be whole: saved, without waiting for an end that can't be told."""
        self.play(UNKNOWN, 4.0)
        self.pause(UNKNOWN)
        self.assertEqual((self.files(), self.slept), (["Band - Song.wav"], []))

    def test_just_before_its_end_and_going_on(self) -> None:
        self.play(SONG, 9.8)
        self.pause()
        self.assertEqual(self.files(), ["Band - Song.wav"])
        self.play(SONG, 0.2)
        self.play(NEXT, 1.0)
        self.assertEqual(self.finished, ["Band - Song.wav"])
        self.assertAlmostEqual(lengths.seconds_of(self.dir / "Band - Song.wav") or 0, 10.0)


class StoppedTest(SongTest):
    """Ctrl+C in the middle of a song."""

    def test_cut_off(self) -> None:
        self.play(SONG, 4.0)
        self.stop()
        self.assertEqual((self.finished, self.files(), self.noted()), ([], [], []))
        self.assertEqual(self.said()[-1], "Deleted Band - Song: cut off by stopping (0:04 of 0:10).")

    def test_cut_off_while_paused(self) -> None:
        self.play(SONG, 4.0)
        self.pause()
        self.stop()
        self.assertEqual((self.finished, self.files()), ([], []))

    def test_in_its_last_moments(self) -> None:
        self.play(SONG, 9.8)
        self.stop()
        self.assertEqual((self.finished, self.files()), (["Band - Song.wav"], ["Band - Song.wav"]))

    def test_after_the_last_song(self) -> None:
        self.play(SONG, 9.9)
        self.pause()
        self.stop()
        self.assertEqual((self.finished, self.files()), (["Band - Song.wav"], ["Band - Song.wav"]))

    def test_length_unknown(self) -> None:
        """A song that plays is cut off; one that is paused may be whole."""
        self.play(UNKNOWN, 4.0)
        self.stop()
        self.assertEqual((self.finished, self.files()), ([], []))
        self.assertEqual(self.said()[-1], "Deleted Band - Song: cut off by stopping (0:04 of ?).")
        self.session = ToldSession(self.dir)
        self.play(UNKNOWN, 4.0)
        self.pause(UNKNOWN)
        self.stop()
        self.assertEqual((self.finished, self.files()), (["Band - Song.wav"], ["Band - Song.wav"]))

    def test_nothing_recorded_yet(self) -> None:
        self.play(SONG, 5.0, recorded=0.0)
        self.stop()
        self.assertEqual((self.finished, self.files(), self.noted()), ([], [], []))
        self.assertEqual(self.said(), ["Now playing: Band - Song"])

    def test_connection_to_spotify_lost(self) -> None:
        for seconds, files in ((4.0, []), (9.9, ["Band - Song.wav"])):
            with self.subTest(seconds=seconds):
                self.session = ToldSession(self.dir)
                self.play(SONG, seconds)
                self.session.end(stopped=False)
                self.assertEqual(self.files(), files)


class CrashTest(SongTest):
    """What the next start does with what a crash left."""

    def leave(self, track: TrackInfo, *seconds: float, name: str = "") -> None:
        for s in seconds:
            write_wav(new_part(self.dir, name or track.file_name, track.length), int(s * RATE), claimed=0)

    def test_cut_off(self) -> None:
        self.leave(SONG, 4.0)
        recover(self.dir)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.said(), ["Last time the recording was cut off:", "Not saved: Band - Song  0:04 of 0:10"])
        self.assertEqual(self.noted(), ["Band - Song  0:04 of 0:10"])

    def test_whole_but_not_saved_yet(self) -> None:
        """The crash came right after the song: nothing of it may get lost."""
        self.leave(SONG, 4.0, 5.9)
        (self.dir / "Band - Song.wav.join").write_bytes(b"half finished")
        recover(self.dir)
        self.assertEqual(self.files(), ["Band - Song.wav"])
        self.assertAlmostEqual(lengths.seconds_of(self.dir / "Band - Song.wav") or 0, 9.9)
        self.assertEqual(self.said()[1:], [f"Saved: {self.dir / 'Band - Song.wav'}"])
        self.assertEqual(self.noted(), [])

    def test_the_limit_is_the_same(self) -> None:
        """The part's name says exactly how long the song is."""
        for seconds, saved in ((9.6, []), (9.75, ["Band - Song.wav"])):
            with self.subTest(seconds=seconds):
                self.leave(replace(SONG, length=9.96), seconds)
                recover(self.dir)
                self.assertEqual(self.files(), saved)

    def test_length_unknown(self) -> None:
        """Also the parts of an older version: their names don't say how long the song is."""
        self.leave(UNKNOWN, 4.0)
        recover(self.dir)
        self.assertEqual((self.files(), self.noted()), ([], ["Band - Song  0:04 of ?"]))

    def test_no_audio_in_it(self) -> None:
        for name, data in (("a", b""), ("b", bytes(5000))):  # a power cut can leave zeros
            (self.dir / f"{name}.wav.part1-10000ms").write_bytes(data)
        recover(self.dir)
        self.assertEqual((self.files(), self.noted()), ([], []))

    def test_finished_files_are_left_alone(self) -> None:
        write_wav(self.dir / "Band - Song.wav", 4 * RATE)
        self.leave(NEXT, 4.0)
        recover(self.dir)
        self.assertEqual(self.files(), ["Band - Song.wav"])

    def test_nothing_left(self) -> None:
        recover(self.dir)
        self.assertEqual((self.files(), self.said()), ([], []))
        self.play(SONG, 1.0)  # setUp's assertLogs wants at least one line


class DiskFullTest(SongTest):
    def test_whole_song_in_two_parts(self) -> None:
        """Its parts can't be joined now: they stay, and the next start joins them."""
        self.play(SONG, 4.0)
        self.pause()
        self.play(SONG, 5.9)
        with mock.patch.object(wav, "repair", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.play(NEXT, 1.0)
        self.assertEqual(self.finished, [])
        self.assertEqual(self.files(), ["Band - Next.wav.part1-10000ms", "Band - Song.wav.part1-10000ms", "Band - Song.wav.part2-10000ms"])
        self.assertRegex(self.said()[-1], r"^Could not save Band - Song \(OSError: .*No space left on device\)\. ")
        self.assertEqual(self.noted(), [])
        self.stop()
        recover(self.dir)
        self.assertEqual(self.files(), ["Band - Song.wav"])
        self.assertAlmostEqual(lengths.seconds_of(self.dir / "Band - Song.wav") or 0, 9.9)


class RunOnTest(SongTest):
    """When the next song is announced, the recorder of the one before runs on for RUN_ON seconds:
    Spotify announces a song up to 0.3 s before the one before it has ended."""

    def test_finished_when_its_time_is_up(self) -> None:
        self.play(SONG, 9.9)
        self.session.tell(NEXT, "Playing")
        self.now += RUN_ON - 0.01
        self.session.tick()
        self.assertEqual(self.finished, [], "its recorder still runs")
        self.now += 0.02
        self.session.tick()
        self.assertEqual(self.finished, ["Band - Song.wav"])

    def test_cut_out_exactly(self) -> None:
        """The end of the song before, Spotify's pause, the song, its recorder's last moments: the
        file holds the song and nothing else."""
        self.pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0), ("silence", 0.3)]
        self.play(SONG, 10.0)
        self.play(NEXT, 1.0)
        out = self.dir / "Band - Song.wav"
        self.assertEqual(self.finished, ["Band - Song.wav"])
        self.assertEqual(lengths.seconds_of(out), 10.0)
        self.assertNotIn(b"\0", out.read_bytes()[44:], "not a moment of the pause or of the song before")

    def test_what_comes_later_is_the_next_songs(self) -> None:
        self.pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 10.0)]
        self.play(SONG, 10.0)
        part = self.dir / "Band - Song.wav.part1-10000ms"
        self.session.tell(NEXT, "Playing")
        later = self.dir / "later.wav"
        write_audio(later, ("silence", 0.3), ("sound", 2.0))  # what the recorder got after that
        with part.open("ab") as f:
            f.write(later.read_bytes()[44:])
        later.unlink()
        self.now += 1.0
        self.session.tick()
        out = self.dir / "Band - Song.wav"
        self.assertEqual(lengths.seconds_of(out), 10.0)
        self.assertNotIn(b"\0", out.read_bytes()[44:])

    def test_skipped_on_in_its_last_moments(self) -> None:
        """Another song comes within RUN_ON seconds: the one before is finished at once."""
        self.play(SONG, 9.9)
        self.session.tell(NEXT, "Playing")
        self.now += 0.1
        self.session.tell(replace(NEXT, ref="c", title="Third"), "Playing")
        self.assertEqual(self.finished, ["Band - Song.wav"])

    def test_stopped_in_its_last_moments(self) -> None:
        """Ctrl+C: its recorder still gets the rest of its moments."""
        self.play(SONG, 9.9)
        self.gets = 0.1  # the next song has only just begun
        self.session.tell(NEXT, "Playing")
        self.now += 0.1
        self.stop()
        self.assertEqual(self.finished, ["Band - Song.wav"])
        self.assertAlmostEqual(self.slept[0], RUN_ON - 0.1)

    def test_its_recorder_quit(self) -> None:
        self.play(SONG, 9.9)
        song = self.session.song
        if song is None or song.proc is None:
            self.fail("no recorder")
        song.proc.poll.return_value = 1
        self.session.tell(NEXT, "Playing")
        self.assertEqual(self.finished, ["Band - Song.wav"], "nothing to wait for")


class NothingToHearTest(SongTest):
    """A song that plays, but nothing comes through Spotify's stream: one that plays as a music video,
    for one. Never saved, and the log says why."""

    def listen(self, track: TrackInfo, *pieces: tuple[str, float]) -> None:
        self.pieces = list(pieces)
        self.play(track, session.LISTEN_AFTER)
        self.session.tell(track, "Playing")  # the next poll

    def test_said_once_in_full(self) -> None:
        self.listen(SONG, ("sound", 0.1), ("silence", 8.0))
        self.listen(NEXT, ("silence", 9.0))
        hint = [line for line in self.said() if line.startswith("No sound")]
        self.assertEqual(len(hint), 2)
        self.assertRegex(hint[0], r"^No sound comes from Spotify for this song\. If it plays as a music video, it can't be"
                                  r" recorded: turn those off in Spotify's settings, under Videos and Canvas\.")
        self.assertEqual(hint[1], "No sound comes from Spotify for this song.")
        self.assertIn("Not saved: Band - Song  0:00 of 0:10", self.said())

    def test_as_long_as_the_song_but_silent(self) -> None:
        self.pieces = [("sound", 0.1), ("silence", 10.4)]
        self.play(SONG, 10.5)
        self.play(NEXT, 1.0)
        self.assertEqual((self.finished, self.noted()), ([], ["Band - Song  0:00 of 0:10"]))

    def test_the_sound_stopped_half_way(self) -> None:
        self.pieces = [("sound", 0.2), ("silence", PAUSE), ("sound", 5.0), ("silence", 5.3)]
        self.play(SONG, 11.0)
        self.play(NEXT, 1.0)
        self.assertEqual((self.finished, self.noted()), ([], ["Band - Song  0:05 of 0:10"]))

    def test_not_said_when_there_is_sound(self) -> None:
        self.listen(SONG, ("sound", 0.2), ("silence", PAUSE), ("sound", 9.3))
        self.assertFalse([line for line in self.said() if line.startswith("No sound")])


class LateTitleTest(SongTest):
    def test_parts_are_renamed(self) -> None:
        self.play(TrackInfo(ref="a"), 0.4)
        self.assertEqual(self.files(), ["unknown - unknown.wav.part1"])
        self.play(SONG, 9.0)
        self.assertEqual(self.files(), ["Band - Song.wav.part1-10000ms"])


if __name__ == "__main__":
    unittest.main()
