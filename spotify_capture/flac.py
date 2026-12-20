"""Finished songs become FLAC files with tags and the album cover.

The work is done by a helper process (this program with --flac-job), one song after the
other, so recording never waits for ffmpeg, the cover download or the Web API. Each song's
job is a file ('Artist - Title.wav.job' next to its WAV): whatever a crash interrupts is
finished on the next start. The WAV is deleted only once the FLAC is safely on the disk.
Only whole songs get here (see recording); one that came out too long is noted (see lengths),
under the name its FLAC got.
"""

import fcntl
import json
import logging
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from spotify_capture import lengths
from spotify_capture.config import Config, ConfigError, load_config
from spotify_capture.files import publish, shown
from spotify_capture.recording import Recording
from spotify_capture.spotify_api import ApiError, SpotifyApi, enrich
from spotify_capture.track import TrackInfo

log = logging.getLogger(__name__)

MAX_COVER = 10_000_000  # bytes


def tags_for(track: TrackInfo) -> dict[str, str]:
    """The FLAC tags, in ffmpeg's names. In the file they become TITLE, ARTIST, ALBUM,
    ALBUMARTIST, TRACKNUMBER, DISCNUMBER, DATE, ISRC and SPOTIFY_URL."""
    tags = {
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "album_artist": ", ".join(track.album_artists),
        "track": str(track.track_number or ""),
        "disc": str(track.disc_number or ""),
        "date": track.release_date,
        "ISRC": track.isrc,
        "SPOTIFY_URL": track.url,
    }
    return {key: value for key, value in tags.items() if value.strip()}


class FlacQueue:
    """The songs waiting for the helper process, which works on the first one."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.jobs: list[Path] = []
        self.proc: subprocess.Popen[str] | None = None

    def add(self, song: Recording) -> None:
        """The song is over: hand its saved WAV over, to become a FLAC file."""
        wav_file, song.file = song.file, None  # the song does not go on into this file any more
        if not (wav_file and wav_file.exists()):
            return
        if not self.config.ffmpeg:
            log.info("Saved: %s (ffmpeg is missing, so no FLAC)", shown(wav_file))
            self._check_length(wav_file, song)
            return
        job = wav_file.with_name(f"{wav_file.name}.job")
        try:
            _write_job(job, {"wav": str(wav_file), "out": str(self.config.output_dir), "track": song.track.to_dict()})
        except Exception as e:  # noqa: BLE001 - e.g. the disk is full: the WAV is safe anyway
            log.warning("Saved: %s (no FLAC: %s: %s)", shown(wav_file), type(e).__name__, e)
            self._check_length(wav_file, song)
            return
        self.jobs.append(job)
        self.poll()

    def _check_length(self, wav_file: Path, song: Recording) -> None:
        """For a song that stays a WAV: the FLAC helper does this for the others."""
        too_long = lengths.too_long(wav_file, lengths.seconds_of(wav_file), song.track, self.config.captures_dir)
        if too_long:
            log.info("Too long: %s", too_long)

    def poll(self) -> None:
        """Pass on what a finished helper says, and start the next one."""
        if self.proc:
            if self.proc.poll() is None:
                return
            proc, self.proc = self.proc, None
            self.jobs.pop(0)
            try:
                output = proc.communicate()[0] or ""
            except (OSError, ValueError) as e:
                output = f"FLAC helper: {e}"
            for line in output.splitlines():
                log.info("%s", line)
        while self.jobs and not self.proc:
            try:
                self.proc = subprocess.Popen(
                    [sys.executable, "-m", "spotify_capture", "--flac-job", str(self.jobs[0])],
                    cwd=self.config.project_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                    process_group=0,  # Ctrl+C is for the main program: a conversion is left to finish
                )
            except OSError as e:
                log.warning("Could not start the FLAC helper for %s (%s); the next start makes that FLAC.",
                            self.jobs.pop(0).name, e)

    def wait(self) -> None:
        """At the end: let the conversions finish, a second or two each."""
        if self.jobs:
            log.info("Finishing %d FLAC file%s...", len(self.jobs), "s" if len(self.jobs) > 1 else "")
        while self.proc:
            try:
                self.proc.wait(timeout=900)
            except subprocess.TimeoutExpired:
                self.proc.kill()  # its job is done again on the next start
                self.proc.wait()
            self.poll()


def helper_main(job: Path) -> int:
    """The helper process: make one FLAC, print one line about it for the main program."""
    try:
        code, message = run_job(job, load_config())
    except ConfigError as e:
        code, message = 1, str(e)
    except Exception as e:  # noqa: BLE001 - the main program reports it; the WAV stays
        code, message = 1, f"Could not make a FLAC ({type(e).__name__}: {e}). The WAV stays where it is."
    if message:
        os.write(1, f"{message}\n".encode(errors="replace"))
    return code


def run_job(job: Path, config: Config, *, wait: bool = True) -> tuple[int, str]:
    """Turn one finished WAV into a FLAC file; returns (exit code, message for the log)."""
    try:
        lock = os.open(job, os.O_RDONLY)
    except FileNotFoundError:
        return 0, ""  # done already
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:  # a helper from before a crash is still at it: it finishes on its own
            return 0, f"{job.name.removesuffix('.wav.job')}: still being made by a helper from before."
        return _convert(job, os.read(lock, 1 << 20), config)
    finally:
        os.close(lock)


def finish_leftovers(config: Config) -> None:
    """At the start: finish the FLAC files a crash interrupted, and clear its temporary files."""
    for temp in [*config.output_dir.glob(".*.flac.tmp"), *config.captures_dir.glob(".cover-*")]:
        pid = temp.name.split(".")[-3] if temp.name.endswith(".flac.tmp") else temp.stem.rpartition("-")[2]
        if not _alive(pid):
            temp.unlink(missing_ok=True)
    for temp in config.captures_dir.glob("*.job.tmp"):
        temp.unlink(missing_ok=True)
    jobs = sorted(config.captures_dir.glob("*.wav.job"))
    if jobs and config.ffmpeg:
        log.info("Finishing the FLAC files that a crash left unfinished:")
    for job in jobs:
        if not config.ffmpeg:
            log.info("ffmpeg is missing, so %s stays a WAV.", job.name.removesuffix(".job"))
            continue
        try:
            message = run_job(job, config, wait=False)[1]
        except Exception as e:  # noqa: BLE001 - the job file stays for the next start
            message = f"Could not make a FLAC of {job.name.removesuffix('.wav.job')} ({type(e).__name__}: {e})."
        for line in message.splitlines():
            log.info("%s", line)


def fetch_cover(url: str, folder: Path) -> Path | None:
    """Download the album cover into folder; None if there is no link or it fails (the FLAC
    is then made without one)."""
    if not url.startswith(("https://", "http://")):  # never file:// or the like
        return None
    try:
        with urllib.request.urlopen(url, timeout=15) as response:  # http(s) only, see above
            data = response.read(MAX_COVER + 1)
    except Exception:  # noqa: BLE001 - no network, link gone ...: a song without a cover is fine
        return None
    kind = ".jpg" if data[:3] == b"\xff\xd8\xff" else ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ""
    if not kind or len(data) > MAX_COVER:
        return None
    path = folder / f".cover-{os.getpid()}{kind}"
    path.write_bytes(data)
    return path


def _convert(job: Path, data: bytes, config: Config) -> tuple[int, str]:
    try:
        content = json.loads(data)
        wav_file = Path(content["wav"])
        out_dir = Path(content["out"])
        track = TrackInfo.from_dict(content["track"])
    except (ValueError, KeyError, TypeError) as e:
        return 1, f"Could not read {job.name} ({e}). The WAV stays in {config.captures_dir.name}/."
    if not wav_file.exists():
        job.unlink(missing_ok=True)
        return 0, ""  # that other helper finished it
    if not config.ffmpeg:
        return 1, f"ffmpeg is missing, so {shown(wav_file)} stays a WAV."
    if not out_dir.is_dir():
        out_dir = config.output_dir  # the folder is gone (a drive unplugged?): use the configured one
    recorded = lengths.seconds_of(wav_file)
    track, api_note = _with_all_artists(track, config)
    cover = fetch_cover(track.art_url, wav_file.parent)
    temp = out_dir / f".{track.file_name}.{os.getpid()}.flac.tmp"
    try:
        error, used = "", None
        for used in [cover, None] if cover else [None]:
            result = subprocess.run(
                _ffmpeg_command(config.ffmpeg, wav_file, temp, tags_for(track), used),
                capture_output=True, text=True, errors="replace", timeout=600, check=False,
            )
            if result.returncode == 0 and _is_flac(temp):
                break
            error = (result.stderr.strip().splitlines() or [f"ffmpeg exit code {result.returncode}"])[-1]
        else:
            return 1, f"Could not make a FLAC of {track.file_name} ({error}). The WAV stays: {shown(wav_file)}"
        with temp.open("rb") as f:
            os.fsync(f.fileno())
        out = publish(temp, out_dir, track.file_name, ".flac")
        wav_file.unlink(missing_ok=True)
        job.unlink(missing_ok=True)
        message = f"Saved: {shown(out)}{'' if used else '  (without cover)'}{api_note}"
        # the FLAC's own length; the WAV's if the FLAC doesn't say (the same audio)
        too_long = lengths.too_long(out, lengths.seconds_of(out) or recorded, track, config.captures_dir)
        return 0, f"{message}\nToo long: {too_long}" if too_long else message
    finally:
        temp.unlink(missing_ok=True)
        if cover:
            cover.unlink(missing_ok=True)


def _with_all_artists(track: TrackInfo, config: Config) -> tuple[TrackInfo, str]:
    """The track with all artists from the Web API, if it is set up; else as it is."""
    if not (config.credentials and track.spotify_id):
        return track, ""
    try:
        return enrich(track, SpotifyApi(config.credentials)), ""
    except ApiError as e:
        return track, f"  (artists from the Spotify app only: {e})"


def _ffmpeg_command(ffmpeg: str, wav_file: Path, out: Path, tags: dict[str, str], cover: Path | None) -> list[str]:
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_file)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:v", "copy",
                "-disposition:v", "attached_pic", "-metadata:s:v", "comment=Cover (front)"]
    cmd += ["-map_metadata", "-1", "-c:a", "flac", "-compression_level", "8"]
    for key, value in tags.items():
        cmd += ["-metadata", f"{key}={value}"]
    return [*cmd, "-f", "flac", str(out)]


def _is_flac(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(4) == b"fLaC"
    except OSError:
        return False


def _write_job(path: Path, content: dict[str, object]) -> None:
    temp = path.with_name(f"{path.name}.tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(content, f)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def _alive(pid: str) -> bool:
    """Whether the process that made a temporary file still runs."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (ValueError, OSError):
        return True  # not ours to judge: leave the file alone
    return True
