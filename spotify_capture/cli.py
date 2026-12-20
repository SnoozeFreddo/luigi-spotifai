"""Start-up: options, settings, the lock, the output for --reroute, crash recovery; then follow
Spotify until stopped, and put back a sound card that --reroute switched over."""

import argparse
import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path

from spotify_capture import flac, outputs, pipewire
from spotify_capture.config import Config, ConfigError, load_config
from spotify_capture.files import shown
from spotify_capture.mpris import SpotifyPlayer
from spotify_capture.recording import recover
from spotify_capture.session import Session, nap

log = logging.getLogger(__name__)

RETRY = 3.0  # seconds between attempts to reach Spotify

EPILOG = """\
settings (next to capture.py):
  config.toml       output_dir: the folder for the FLAC files (default: captures)
  credentials.toml  a Spotify Web API app, to get all artists of a song (see README.md)

environment:
  SPOTIFY_CAPTURE_TARGET=name    record another PipeWire node (default: spotify)
  SPOTIFY_CAPTURE_REROUTE=1      same as --reroute

Only whole songs are saved. Songs that were skipped or didn't get recorded to the end are
deleted; captures/length-check.log lists them.

Stop with Ctrl+C. The song playing at that moment is cut off, so it is deleted, unless it got
recorded to the end.
"""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="spotify-capture",
        allow_abbrev=False,  # a mistyped option is an error, not a guess
        description="Records every song the Spotify desktop app plays, one tagged FLAC file per song.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--force-volume", action="store_true",
        help="pin Spotify's own volume to 100%% while running (restored at the end); use the system "
             "volume for listening",
    )
    parser.add_argument(
        "--reroute", action="store_true",
        help="ask at the start which of the PC's audio outputs Spotify should play through while "
             "running, switching its sound card over if needed (all restored at the end); the "
             "recording is not affected",
    )
    parser.add_argument("--flac-job", type=Path, help=argparse.SUPPRESS)  # the FLAC helper process
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.flac_job:
        sys.exit(flac.helper_main(args.flac_job))
    _setup_logging()
    try:
        config = load_config(force_volume=args.force_volume, reroute=args.reroute)
        _prepare_folders(config)
    except ConfigError as e:
        sys.exit(str(e))
    _single_instance(config.captures_dir)  # the lock stays until the program ends
    card = outputs.CardSwitch(config.captures_dir)
    try:
        card.restore_after_crash()
        reroute_to = _reroute(card) if config.reroute else None
        recover(config.captures_dir)
        flac.finish_leftovers(config)
        _report_setup(config)
        asyncio.run(_follow_spotify(config, reroute_to))
    except KeyboardInterrupt:  # Ctrl+C before the recording got going: what is left waits
        log.info("Stopped.")
    finally:
        card.restore()


def _reroute(card: outputs.CardSwitch) -> pipewire.Sink:
    """--reroute: ask which output Spotify should play through, and switch its card over to it."""
    choice = choose_output(outputs.list_outputs())
    try:
        return card.apply(choice)
    except outputs.SwitchError as e:
        sys.exit(f"--reroute: {e}, so nothing was recorded.")


def _answer(prompt: str) -> str:
    """input(), but an answer that doesn't come from a terminal (piped in) is shown as well, so
    the output reads as if it had been typed."""
    answer = input(prompt)
    if not sys.stdin.isatty():
        print(answer)
    return answer


def choose_output(choices: list[outputs.Output], ask: Callable[[str], str] = _answer) -> outputs.Output:
    """--reroute: list the audio outputs and ask which one Spotify should play through. Ends
    the program if there are none, or if nobody can answer (no terminal)."""
    if not choices:
        sys.exit("--reroute: no audio outputs found. Is PipeWire running? (wpctl status lists them)")
    print("Which output should Spotify play through while recording? (Ctrl+C quits)")
    for number, choice in enumerate(choices, 1):
        notes = ("  (default)" if choice.default else "") + ("  (switches the card over)" if choice.port else "")
        print(f"  {number}) {choice.label}{notes}")
    numbers = "1" if len(choices) == 1 else f"1-{len(choices)}"
    while True:
        try:
            answer = ask(f"Output ({numbers}): ")
        except KeyboardInterrupt:
            print()  # so that "Stopped." gets a line of its own
            raise
        except (EOFError, OSError, RuntimeError):
            # Ctrl+D, or no terminal: stdin is /dev/null, unreadable (nohup) or closed ("lost sys.stdin")
            with contextlib.suppress(OSError):
                print()
            sys.exit("--reroute: no answer, so nothing was recorded. It asks which output to use, "
                     "so start it in a terminal.")
        try:
            number = int(answer)
        except ValueError:
            number = 0
        if 1 <= number <= len(choices):
            return choices[number - 1]
        print(f"Please type one of the numbers above ({numbers}).")


async def _follow_spotify(config: Config, reroute_to: pipewire.Sink | None) -> None:
    """Follow Spotify until a stop is requested; reconnect when the D-Bus connection is lost."""
    stop, wake = asyncio.Event(), asyncio.Event()

    def request_stop() -> None:
        stop.set()
        wake.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, request_stop)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # the terminal closed (unless run with nohup)
        loop.add_signal_handler(signal.SIGHUP, request_stop)
    flacs = flac.FlacQueue(config)
    while not stop.is_set():
        player = await _connect(stop, wake)
        if player is None:
            break
        await Session(config, player, flacs, reroute_to).run(stop, wake)
    log.info("Stopped.")


async def _connect(stop: asyncio.Event, wake: asyncio.Event) -> SpotifyPlayer | None:
    """Wait until Spotify can be reached on the session bus; None if stopped meanwhile."""
    reported = ""
    while True:
        wake.clear()
        player = SpotifyPlayer(wake)
        try:
            await player.connect()
        except Exception as e:  # noqa: BLE001 - Spotify isn't there yet, in whatever way
            problem = f"{type(e).__name__}: {e}"
            if problem != reported:
                log.info("Waiting for Spotify... (%s)", problem)
                reported = problem
        else:
            return player
        await nap(wake, RETRY)
        if stop.is_set():
            return None


def _setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.raiseExceptions = False  # a closed terminal must not end the recording


def _prepare_folders(config: Config) -> None:
    try:
        config.output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ConfigError(f"Can't use output_dir {config.output_dir} ({e}). Check config.toml.") from e
    if not os.access(config.output_dir, os.W_OK | os.X_OK):
        raise ConfigError(f"Can't write to output_dir {config.output_dir}. Check config.toml.")
    config.captures_dir.mkdir(exist_ok=True)


def _single_instance(folder: Path) -> int:
    lock = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released by the kernel when the program ends
    except BlockingIOError:
        sys.exit("spotify-capture is already running.")
    return lock


def _report_setup(config: Config) -> None:
    if not config.ffmpeg:
        log.info("ffmpeg is missing, so finished songs stay WAV files in %s/.", config.captures_dir.name)
        return
    log.info("Finished songs are saved to %s as FLAC.", shown(config.output_dir))
    if not config.credentials:
        log.info("Artists: only what the Spotify app reports (often just the first one). "
                 "README.md explains how to get all of them.")
