"""Where a song is in its recording, and how much of it got recorded, going by how long Spotify
says it is.

Spotify announces a song up to 0.3 s before the one before it has ended. So a recording begins
with the last sound of the song before, then comes a pause of exactly PAUSE seconds (digital
silence), then the song. To get all of its end, the recorder runs on for RUN_ON seconds when the
next song is announced: until then that pause has always begun. locate() finds the song in there.
Tried on real recordings, whole songs came out as long as Spotify says, or a few hundredths longer.

Only whole songs are saved (see Recording.whole). The others get a line in
captures/length-check.log that says how much of them got recorded: '2026-12-15 13:33:51
Artist - Title  2:58 of 5:55'. So does a saved song that came out longer than it is (repeated or
rewound), with its file instead of its name.
"""

import math
import time
from pathlib import Path
from typing import NamedTuple

from spotify_capture import wav
from spotify_capture.files import shown
from spotify_capture.track import TrackInfo

LOG_NAME = "length-check.log"
PAUSE = 0.5    # seconds of digital silence that Spotify plays between two songs (gapless playback off)
RUN_ON = 0.4   # seconds that a song's recorder runs on when the next song is announced
SHORT = 0.25   # seconds of a song that may be missing: a little gets lost at each pause, for one
LONG = 2.0     # seconds: a recording that is longer than the song by more than this holds more than it
MOSTLY = 0.85  # so much of a song has to lie before its last sound: else its recording is mostly silence
SKIPPED = 3.0  # a song that played for at most this many seconds was skipped: not worth a line


class Span(NamedTuple):
    """Where a song is in its recording, in seconds."""

    start: float
    end: float
    missing: float  # seconds of the song's length that aren't there; below 0: nothing is missing
    heard: float    # how much of the song there is up to its last sound


def clock(seconds: float) -> str:
    """'3:45'"""
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def amount(recorded: float, length: float) -> str:
    """'2:58 of 5:55'; '2:58 of ?' if the song's length is unknown. With tenths if it would look
    like all of the song without them: '5:54.1 of 5:54.9'."""
    if length <= 0:
        return f"{clock(recorded)} of ?"
    if int(recorded) == int(length):
        return " of ".join(f"{clock(seconds)}.{int(seconds * 10) % 10}" for seconds in (recorded, length))
    return f"{clock(recorded)} of {clock(length)}"


def locate(files: list[Path], length: float, upto: float = math.inf) -> Span:
    """Find a song that is `length` seconds long (0: unknown) in its recording: the files, one after
    the other. Only their first `upto` seconds count, what comes then is the next song's.

    The song starts PAUSE seconds after the last sound of the song before, or later: at its own
    first sound at the latest. If its last sound is its very end, then it starts `length` seconds
    before that. It is never cut off in the middle of a sound: a few songs are a bit longer than
    Spotify says. Only sound within the song counts as heard. What comes once the next song was
    announced counts only if it goes on from the song's own sound without a break: else it is
    the next song's."""
    parts = {path: info for path in files if path.exists() and (info := wav.read_info(path)) and info.audio}
    total = min(sum(info.seconds for info in parts.values()), upto)

    def sound_until(until: float) -> float:
        """When the last sound up to then ends; 0 if there is none."""
        before, found = 0.0, 0.0  # seconds in the files before this one
        for path, info in parts.items():
            if until > before and (sound := wav.last_sound(path, info, until - before)):
                found = before + sound
            before += info.seconds
        return found

    last = sound_until(total)
    first = next(iter(parts.items()), None)
    pause = first and (wav.first_silence(*first, shortest=PAUSE - 0.1, within=0.6)  # the pause, or its end:
                       or wav.first_silence(*first, shortest=0.0, within=0.0))  # the recording began in it
    earliest = latest = 0.0
    if pause:
        begin, latest = pause
        earliest = min(begin + PAUSE, latest) if begin else 0.0  # 0: it begins somewhere in the pause
    start = min(max(last - length, earliest), latest) if length > 0 else earliest
    end = total  # repeated, or paused or stopped in the middle of a sound: all of it is kept
    if length > 0 and last - start <= length + LONG:
        if total - last > 0.02:  # silence after it: never cut into a sound
            end = min(max(start + length, last), total)
        elif upto < math.inf:  # the next song began without a pause (gapless playback)
            end = min(start + length, total)
    heard_end = sound_until(min(end, start + length) if length > 0 else end)  # only within the song
    if upto < math.inf:
        own = sound_until(upto - RUN_ON)  # by the time the next song was announced
        heard_end = min(heard_end, own if own <= start else own + _sound_goes_on(parts, own, upto))
    return Span(start, end, length - (total - start), max(heard_end - start, 0.0))


def _sound_goes_on(parts: dict[Path, wav.WavInfo], since: float, until: float) -> float:
    """For how long the sound that is there at `since` goes on, up to `until`, before it breaks
    off (for at least a tenth of a second)."""
    before = 0.0
    for path, info in parts.items():
        if since < before + info.seconds:
            gap = wav.first_silence(path, info, shortest=0.1, within=until - since, after=since - before)
            return min(gap[0] + before, until) - since if gap else until - since
        before += info.seconds
    return 0.0


def seconds_of(path: Path) -> float | None:
    """How long a saved song is, going by its FLAC STREAMINFO block or its WAV header; None if
    that can't be told."""
    try:
        with path.open("rb") as f:
            head = f.read(26)
        if head[:4] == b"fLaC":
            if len(head) < 26 or head[4] & 0x7F:  # STREAMINFO is always the first block
                return None
            # 20 bits sample rate, 3 channels, 5 bits per sample, 36 the number of samples
            bits = int.from_bytes(head[18:26], "big")
            rate, samples = bits >> 44, bits & ((1 << 36) - 1)
            return samples / rate if rate and samples else None
        info = wav.read_info(path)
    except OSError:
        return None
    return info.seconds if info else None


def not_saved(name: str, recorded: float, track: TrackInfo, played: float, folder: Path) -> str:
    """A song that isn't saved, as only `recorded` seconds of it got recorded while it played for
    `played` seconds: note it in folder/length-check.log, unless it was skipped at once (or is an
    ad). Returns what to say about it on the console."""
    what = f"{name}  {amount(recorded, track.length)}"
    return what if track.is_ad or played <= SKIPPED else note(folder, what)


def too_long(saved: Path, seconds: float | None, track: TrackInfo, folder: Path) -> str:
    """Note a saved song that is `seconds` long in folder/length-check.log if it came out longer
    than the song. Returns what to say about it on the console; '' if all is well."""
    if track.is_ad or track.length <= 0 or seconds is None or seconds - track.length <= LONG:
        return ""
    return note(folder, f"{shown(saved)}  {amount(seconds, track.length)}")


def note(folder: Path, what: str) -> str:
    """Add a line to folder/length-check.log: the time, then `what`. Returns `what` for the
    console, with the reason if it couldn't be noted."""
    path = folder / LOG_NAME
    try:
        with path.open("a", encoding="utf-8", errors="replace") as f:  # it must never stop a recording
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {what}\n")
    except OSError as e:
        return f"{what}  (could not note it in {shown(path)}: {e})"
    return what
