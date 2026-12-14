"""One song on the disk while it plays: its WAV parts and the pw-record writing the last one.

Only what is being recorded right now is a '.part' file ('Artist - Title.wav.part1'). When
the song is paused or over, save() turns the parts into one WAV ('Artist - Title.wav'). The
name is in the file name from the first second, so after a crash recover() can still save
what was recorded, as 'Artist - Title (incomplete).wav'.
"""

import logging
import signal
import subprocess
import time
from pathlib import Path

from spotify_capture import lengths, pipewire, wav
from spotify_capture.files import new_part, publish, shown
from spotify_capture.track import TrackInfo

log = logging.getLogger(__name__)

MIN_SECONDS = 1.0  # shorter recordings are leftovers of skipping through songs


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
        self.held = False              # paused before MIN_SECONDS: the parts wait for the rest
        self.file: Path | None = None  # the saved WAV of a paused song
        self.ran = 0.0                 # seconds pw-record ran for this song, all parts: it played meanwhile
        self.ran_since = 0.0           # when the running pw-record was started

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
            self.parts.insert(0, self.file.rename(new_part(self.folder, self.name)))
        self.file = None
        self.held = False
        self.parts.append(new_part(self.folder, self.name))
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
        self.parts = [part.rename(new_part(self.folder, self.name)) for part in self.parts]

    def seconds(self) -> float:
        """How much of the song is on the disk."""
        files = self.parts or ([self.file] if self.file else [])
        infos = [wav.read_info(path) for path in files if path.exists()]
        return sum(info.seconds for info in infos if info)

    def save(self, *, over: bool = True) -> Path | None:
        """Turn the recorded parts into one WAV and return it; None if nothing is worth keeping.
        While the song is only paused (over=False), a recording under MIN_SECONDS is left as
        it is, for when the song goes on. A power cut can come at any point: the parts only go
        away once the finished file is on the disk."""
        self.stop()
        parts, self.parts = self.parts, []
        infos = {part: wav.read_info(part) for part in parts if part.exists()}
        seconds = sum(info.seconds for info in infos.values() if info)
        self.held = seconds < MIN_SECONDS and not over
        if self.held:
            self.parts = list(infos)
            return None
        if seconds < MIN_SECONDS:
            for part, info in infos.items():
                if info or part.stat().st_size == 0:
                    part.unlink()
            return None
        good = {part: info for part, info in infos.items() if info and info.audio}
        for part in good:
            wav.repair(part)
        done = list(good)
        if len(good) > 1:
            joined = self.folder / f"{self.name}.wav.join"
            try:
                wav.join(good, joined)
                done = [joined]
            except OSError as e:  # e.g. the disk is full
                log.warning("Can't join the parts of %s (%s); saving them one by one.", self.name, e)
                joined.unlink(missing_ok=True)
        for path in done:
            self.file = publish(path, self.folder, self.name, ".wav")
        for part in infos:
            part.unlink(missing_ok=True)  # joined or empty; a published part is gone already
        return self.file

    def discard(self) -> None:
        """Delete everything recorded of this song."""
        self.stop()
        for path in [*self.parts, *([self.file] if self.file else [])]:
            path.unlink(missing_ok=True)
        self.parts, self.file, self.held = [], None, False


def save_reported(song: Recording, *, over: bool = True) -> Path | None:
    """save(), and say so in the log if nothing came of it: in length-check.log too if the song
    played for a while. Whatever fails, the .part files stay for the next start."""
    try:
        out = song.save(over=over)
    except Exception as e:  # noqa: BLE001 - nothing is lost: the parts stay for the next start
        log.error("Could not save %s (%s: %s). What was recorded is still in %s/ as .part files and "
                  "will be saved on the next start.", song.name, type(e).__name__, e, song.folder.name)
        return None
    if out is None and not song.held:
        lost = lengths.check_unsaved(song.name, song.track, song.ran, song.folder, under=MIN_SECONDS)
        if lost:
            log.warning("%s", lost)
        else:
            log.info("Not saved, under %.0f second long: %s", MIN_SECONDS, song.name)
    return out


def recover(folder: Path) -> None:
    """Save the songs a crash or power cut left unfinished; their names are in the file names.
    They stay WAV files in the captures folder: they are no whole songs."""
    for leftover in folder.glob("*.wav.join"):
        leftover.unlink()  # its parts are still there
    cut_off: dict[str, list[tuple[int, Path]]] = {}
    for part in folder.glob("*.wav.part*"):
        name, _, number = part.name.rpartition(".wav.part")
        if number.isdecimal():
            cut_off.setdefault(name, []).append((int(number), part))
    if cut_off:
        log.info("Last time the recording was cut off. Saving what is there:")
    for name, parts in sorted(cut_off.items()):
        song = Recording(TrackInfo(), folder, target="")
        song.name = f"{name} (incomplete)"
        song.parts = [part for _, part in sorted(parts)]
        out = save_reported(song)
        if out:
            log.info("Saved: %s", shown(out))
