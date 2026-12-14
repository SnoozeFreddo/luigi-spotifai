"""The length check: is a saved song as long as Spotify says the song is?

A song whose file came out more than SLACK seconds shorter or longer is noted in
captures/length-check.log, with the likely reason, and so is a song that played without
anything getting recorded. A skipped song shows up there too: its file is only part of it.

What happened is told apart by how long the song's recorder ran: it runs while the song plays.
If it ran much longer than what is in the file, audio got lost while the song played; if not,
only part of the song was played.
"""

import time
from pathlib import Path

from spotify_capture import wav
from spotify_capture.files import shown
from spotify_capture.track import TrackInfo

LOG_NAME = "length-check.log"
SLACK = 2.0  # seconds a file may be shorter or longer than the song


def clock(seconds: float) -> str:
    """'3:45.2'"""
    tenths = round(seconds * 10)
    return f"{tenths // 600}:{tenths % 600 // 10:02d}.{tenths % 10}"


def problem(recorded: float, length: float, ran: float | None = None) -> str:
    """What is wrong with a file of `recorded` seconds of a song `length` seconds long; '' if
    nothing, or if the length is unknown. `ran`: how long the recorder ran (None: unknown)."""
    if length <= 0 or abs(recorded - length) <= SLACK:
        return ""
    both = f"{clock(recorded)} of {clock(length)}"
    if recorded > length:
        return f"{both}, {clock(recorded - length)} too long (repeated or rewound?)"
    short = f"{both}, {clock(length - recorded)} short"
    if ran is None:
        return short
    if ran - recorded > SLACK:
        return f"{short}: about {clock(ran - recorded)} of what played didn't get recorded"
    return f"{short}: only part of it played while recording (skipped?)"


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


def check(saved: Path, seconds: float | None, track: TrackInfo, ran: object, folder: Path) -> str:
    """The length check of a song that got saved: `seconds` long, the recorder ran `ran`
    seconds (as the FLAC job file says: anything else than a number means unknown). Returns ''
    if all is well; else notes the problem in folder/length-check.log and returns a line about
    it for the console."""
    if track.is_ad or seconds is None:
        return ""
    what = problem(seconds, track.length, float(ran) if isinstance(ran, (int, float)) else None)
    if not what:
        return ""
    return f"Length check: {what}. {note(folder, shown(saved), what, track.url)}"


def check_unsaved(name: str, track: TrackInfo, ran: float, folder: Path, *, under: float) -> str:
    """The length check of a song of which nothing was saved: under `under` seconds of it got
    recorded. That is a problem if the recorder ran much longer, as the song played meanwhile.
    Returns '' or, as check() does, a line for the console."""
    if track.is_ad or ran - under <= SLACK:
        return ""
    what = f"nothing got recorded, though it played for {clock(ran)} (Spotify's audio never came?)"
    return f"Length check, {name}: {what}. {note(folder, f'{name} (not saved)', what, track.url)}"


def note(folder: Path, name: str, what: str, url: str) -> str:
    """Add a line to folder/length-check.log: when, which file, what is wrong with it, the
    song's Spotify link. Returns where it was noted, or why it couldn't be."""
    path = folder / LOG_NAME
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {name}  {what}" + (f"  {url}" if url else "")
    try:
        with path.open("a", encoding="utf-8", errors="replace") as f:  # it must never stop a recording
            f.write(f"{line}\n")
    except OSError as e:
        return f"(Could not note it in {shown(path)}: {e})"
    return f"Noted in {shown(path)}."
