"""One song on the disk while it plays: its WAV parts and the pw-record writing the last one.

Only whole songs are saved. Until all of a song is there, it is a '.part' file ('Artist -
Title.wav.part1-225900ms': the song is 225.9 s long), or several after a pause. When the song is over,
save() cuts it out of the parts, from its first to its last moment, into one WAV ('Artist -
Title.wav') if they hold the whole song, and deletes them if not. What a crash leaves behind is
judged by the same rule at the next start (recover()): the song that was cut off by it is deleted.
"""

import logging
import math
import signal
import subprocess
import time
from pathlib import Path

from spotify_capture import lengths, pipewire, wav
from spotify_capture.files import leftover_parts, new_part, publish, shown
from spotify_capture.track import TrackInfo

log = logging.getLogger(__name__)

MIN_SECONDS = 1.0  # with less than that to hear it is no song, whatever Spotify says about its length


class Recording:
    """One song: its parts on the disk and the pw-record process."""

    def __init__(self, track: TrackInfo, folder: Path, target: str) -> None:
        self.track = track
        self.name = track.file_name    # of its files
        self.since = time.monotonic()
        self.folder = folder
        self.target = target
        self.rate: int | None = None   # all parts are recorded at one rate, so they can be joined
        self.proc: subprocess.Popen[bytes] | None = None  # the running pw-record
        self.parts: list[Path] = []    # recorded but not saved yet (several after a pause)
        self.held = False              # paused before its end: the parts wait for the rest
        self.cut_off = False           # by a crash or by stopping: it won't go on
        self.file: Path | None = None  # the saved WAV
        self.upto = math.inf           # so many seconds of the recording are this song's, see run_on()
        self.ran = 0.0                 # seconds pw-record ran for this song, all parts: it played meanwhile
        self.ran_since = 0.0           # when the running pw-record was started
        self.listened = False          # whether the session checked that there is something to hear

    @property
    def complete(self) -> bool:
        return self.track.complete

    @property
    def recording(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, rate: int | None) -> None:
        """Record into a new part. After a pause, the saved WAV becomes the first part again."""
        self.stop()  # only has something to do if pw-record quit on its own
        self.rate = self.rate or rate
        if self.file and self.file.exists():
            self.parts.insert(0, self.file.rename(self._new_part()))
        self.file = None
        self.held = False
        self.parts.append(self._new_part())
        self.proc = pipewire.record(self.parts[-1], self.target, self.rate)
        self.ran_since = time.monotonic()

    def stop(self) -> None:
        """Stop pw-record; it finishes its file on SIGINT."""
        if self.proc is None:
            return
        try:
            self.proc.send_signal(signal.SIGINT)
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc = None
        self.ran += time.monotonic() - self.ran_since  # if it quit on its own, the song played on without it

    def rename(self, track: TrackInfo) -> None:
        """Title or artist arrived late: rename the parts (pw-record doesn't mind)."""
        self.track, self.name = track, track.file_name
        self.parts = [part.rename(self._new_part()) for part in self.parts]

    def run_on(self) -> None:
        """The next song was announced. This one's last moments are still to come: what gets
        recorded in the next RUN_ON seconds is still its own, but nothing after that."""
        infos = [wav.read_info(part) for part in self.parts if part.exists()]
        self.upto = sum(info.seconds for info in infos if info) + lengths.RUN_ON

    def span(self) -> lengths.Span:
        """Where the song is in what is on the disk."""
        return lengths.locate(self.parts or ([self.file] if self.file else []), self.track.length, self.upto)

    def whole(self, span: lengths.Span) -> bool:
        """Whether all of the song is on the disk: nothing else gets saved. Where that can't be
        told (Spotify didn't say how long the song is, or it is an ad), it is taken for whole,
        unless it was cut off. A recording that is mostly silence is no song."""
        if span.heard < MIN_SECONDS:
            return False
        if self.track.is_ad or self.track.length <= 0:
            return not self.cut_off
        return span.missing <= lengths.SHORT and span.heard >= self.track.length * lengths.MOSTLY

    def save(self, span: lengths.Span, *, over: bool = True) -> Path | None:
        """Cut the song out of the recorded parts, as `span` says, and return the WAV, if it is
        whole. If not, return None and delete the parts; but while the song is only paused
        (over=False), they are left as they are, for when it goes on. A power cut can come at any
        point: the parts of a whole song only go away once the finished file is on the disk."""
        self.stop()
        whole = self.whole(span)
        self.held = not (whole or over)
        if self.held:
            return None
        if not whole:
            self.discard()
            return None
        parts, self.parts = self.parts, []
        infos = {part: info for part in parts if part.exists() and (info := wav.read_info(part))}
        joined = self.folder / f"{self.name}.wav.join"
        try:
            wav.join(infos, joined, span.start, span.end)
        except OSError:  # e.g. the disk is full
            joined.unlink(missing_ok=True)
            raise
        self.file = publish(joined, self.folder, self.name, ".wav")
        for part in parts:
            part.unlink(missing_ok=True)
        return self.file

    def discard(self) -> None:
        """Delete everything recorded of this song."""
        self.stop()
        for path in [*self.parts, *([self.file] if self.file else [])]:
            path.unlink(missing_ok=True)
        self.parts, self.file, self.held = [], None, False

    def _new_part(self) -> Path:
        return new_part(self.folder, self.name, self.track.length)


def save_reported(song: Recording, *, over: bool = True) -> Path | None:
    """save(), and say so if the song is over and wasn't saved, as it isn't whole: on the console,
    and in length-check.log unless it was skipped at once. If saving a whole song fails, its .part
    files stay for the next start."""
    try:
        song.stop()
        span = song.span()
        out = song.save(span, over=over)
    except Exception as e:  # noqa: BLE001 - nothing is lost: the parts stay for the next start
        log.error("Could not save %s (%s: %s). What was recorded is still in %s/ as .part files; "
                  "the next start tries again.", song.name, type(e).__name__, e, song.folder.name)
        return None
    if out is None and not song.held:
        played = max(song.ran, span.heard)
        log.info("Not saved: %s", lengths.not_saved(song.name, span.heard, song.track, played, song.folder))
    return out


def recover(folder: Path) -> None:
    """Clean up after a crash or power cut: the song it cut off is deleted. A song that was all
    there but not saved yet is saved now (it stays a WAV: its tags are not known any more)."""
    for leftover in folder.glob("*.wav.join"):
        leftover.unlink()  # its parts are still there
    songs = leftover_parts(folder)
    if songs:
        log.info("Last time the recording was cut off:")
    for (name, length), parts in songs.items():
        song = Recording(TrackInfo(length=length), folder, target="")
        song.name, song.parts, song.cut_off = name, parts, True
        out = save_reported(song)
        if out:
            log.info("Saved: %s", shown(out))
