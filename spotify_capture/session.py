"""Follows what the Spotify app plays and records it, one Recording per song.

Every poll (once a second, or right away when Spotify signals a change) reads the song and
the playback status, then:
  - another song plays: record it; the previous one is finished and becomes a FLAC file
  - paused or stopped: save what there is (when the song goes on, it goes on in that file)
  - title or artist arrived late: rename the files
When the program is stopped, the song playing then is cut off, so it is deleted, unless it got
recorded to the end (see keep_when_stopped).

A song's recorder is started as soon as the song plays, even before Spotify's stream is there:
pw-record waits for the stream and is connected the moment it appears, so nothing of the song's
start is lost. Until the stream is there, it is looked for every STREAM_CHECK seconds, so that
--reroute moves it to the chosen output at once. The log says when a stream it waited for is
there, and if it still isn't there after WAIT_FAST seconds.

Everything runs in one thread on purpose: pw-record is started with a pre-exec hook, which is
only safe without threads. The PipeWire tools are quick and all have timeouts.
"""

import asyncio
import contextlib
import logging
import time

from spotify_capture import pipewire
from spotify_capture.config import Config
from spotify_capture.files import shown
from spotify_capture.flac import FlacQueue
from spotify_capture.mpris import SpotifyPlayer
from spotify_capture.recording import Recording, save_reported
from spotify_capture.track import TrackInfo

log = logging.getLogger(__name__)

POLL = 1.0           # seconds between polls
STREAM_CHECK = 0.01  # seconds between looks for a song's stream until it is there (pw-dump takes ~10 ms)
WAIT_FAST = 10.0     # seconds: looking for it that often stops after this (Spotify plays elsewhere?)
DEFAULT_RATE = 44100 # Spotify's sample rate, until its stream tells
RENAME_WINDOW = 10   # seconds: a later title change could already be the next song's title
END_SLACK = 3.0      # a song at most this much short of its length counts as recorded to the end


def keep_when_stopped(recorded: float, length: float, *, recording: bool) -> bool:
    """Stopped in the middle of a song: keep it only if it got recorded (nearly) to the end.
    Without a length from Spotify, a paused song is kept (it may be complete), a recording one
    is not."""
    if length > 0:
        return recorded >= length - END_SLACK
    return not recording


async def nap(wake: asyncio.Event, seconds: float) -> None:
    """Sleep, but not past a change in Spotify or a request to stop."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(wake.wait(), seconds)


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


class Session:
    """Records while one D-Bus connection to Spotify lasts."""

    def __init__(
        self, config: Config, player: SpotifyPlayer, flacs: FlacQueue, reroute_to: pipewire.Sink | None = None
    ) -> None:
        self.config = config
        self.player = player
        self.flacs = flacs
        self.song: Recording | None = None
        self.trouble = ""                  # the last D-Bus error, reported only once
        self.stream = StreamWait()         # while the song's recorder waits for Spotify's stream
        self.rate: int | None = DEFAULT_RATE  # the sample rate of Spotify's stream, as it last said
        self.volume = VolumePin(enabled=config.force_volume)
        self.routing = Routing(reroute_to)

    async def run(self, stop: asyncio.Event, wake: asyncio.Event) -> None:
        log.info("Watching Spotify. Recording target='%s'. Ctrl+C to stop.", self.config.target)
        try:
            while not stop.is_set() and self.player.connected:
                wake.clear()
                state = await self._read()
                if state is None:
                    continue  # Spotify is just slow: leave the recording alone
                if stop.is_set():
                    break
                delay = self._step(*state)
                self.flacs.poll()
                await self._wait(wake, delay)
        finally:
            self._close(cancelled=stop.is_set())

    async def _wait(self, wake: asyncio.Event, seconds: float) -> None:
        """Sleep until the next poll, but not past a change in Spotify. While the song's recorder
        waits for its stream, look for it every STREAM_CHECK seconds meanwhile (without asking
        Spotify). Not while it is paused: that would start the recorder again."""
        end = time.monotonic() + seconds
        song = self.song
        while song and song.recording and self.stream.look_often():
            left = end - time.monotonic()
            if left <= 0 or wake.is_set():
                return
            await nap(wake, min(STREAM_CHECK, left))
            if not wake.is_set():
                try:
                    self._keep_recording(song)
                except Exception as e:  # noqa: BLE001 - as in _step: the recording must go on
                    log.error("Error (%s: %s); retrying...", type(e).__name__, e)
        await nap(wake, end - time.monotonic())

    async def _read(self) -> tuple[TrackInfo, str] | None:
        """What plays and the playback status; None if Spotify doesn't answer in time."""
        try:
            meta = await self.player.get("Metadata")
            status = await self.player.get("PlaybackStatus")
        except Exception as e:  # noqa: BLE001 - Spotify is slow, closed or gone
            if repr(e) != self.trouble:
                log.warning("D-Bus error (%s: %s); retrying...", type(e).__name__, e)
            self.trouble = repr(e)
            if isinstance(e, TimeoutError):
                return None
            return TrackInfo(), "Stopped"  # Spotify was closed
        self.trouble = ""
        return TrackInfo.from_mpris(meta if isinstance(meta, dict) else {}), str(status)

    def _step(self, track: TrackInfo, status: str) -> float:
        """One poll's decisions; returns the seconds until the next poll."""
        song = self.song
        playing = status == "Playing" and bool(track.ref)
        over = bool(song and playing and track.ref != song.track.ref)
        # The recording to save: its song is over (another one plays) or paused, or Spotify is
        # gone. One paused in its first second was left as it is: it waits for the rest.
        ended = song if song and song.parts and (over or not (playing or song.held)) else None
        delay = POLL
        if not playing:
            self.stream.reset()  # no recorder runs now, so none waits for Spotify's stream
        try:
            if playing:
                delay = self._keep_recording(self._follow(track))
        except Exception as e:  # noqa: BLE001 - one failing song must not end an all-night recording
            log.error("Error (%s: %s); retrying...", type(e).__name__, e)
        if ended:
            self._finish(ended, over=over)  # only now: the next song is already being recorded
        return delay

    def _follow(self, track: TrackInfo) -> Recording:
        """Keep self.song in step with what plays."""
        song = self.song
        if song is None or track.ref != song.track.ref:
            if song and song.file and not song.parts:
                self.flacs.add(song)  # it was paused, and now another song plays: it is over
            song = self.song = Recording(track, self.config.captures_dir, self.config.target)
            self.stream.reset()
            log.info("Now playing: %s", track.label)
        elif track.file_name != song.name and (not song.complete or time.monotonic() - song.since < RENAME_WINDOW):
            song.rename(track)
            log.info("Now playing: %s  (corrected)", track.label)
        if track.file_name == song.name:  # info about this song, not half of the next one's
            song.track = song.track.merged(track)
        return song

    def _keep_recording(self, song: Recording) -> float:
        """Make sure pw-record runs while the song plays; keep volume and routing in place."""
        if song.recording and not self.stream.waiting and not (self.volume.enabled or self.routing.enabled):
            return POLL
        node = self._find_stream()
        started = not song.recording
        if started:
            if song.proc:
                log.warning("The recorder stopped unexpectedly, starting it again.")
            # Right away, even if Spotify's stream isn't there yet: pw-record waits for it.
            song.start(node.rate if node else self.rate)
        if node is None:
            self.stream.missing(recorder_started=started)
            return POLL
        if started or self.stream.waiting:
            self._check_slider(node)
        self.stream.found()
        self.volume.pin(node)
        return POLL

    def _find_stream(self) -> pipewire.Node | None:
        """Spotify's stream while it plays. Each of its streams is moved to the chosen output
        (--reroute) as soon as it is there, before it plays; its sample rate is noted."""
        nodes = pipewire.spotify_nodes(self.config.target)
        for node in nodes:
            self.routing.apply(node)
            self.rate = node.rate or self.rate
        return next((node for node in nodes if node.state == "running"), None)

    def _check_slider(self, node: pipewire.Node) -> None:
        """Spotify's own volume is applied before the recording: say so if it isn't at 100%."""
        if self.config.force_volume:
            return
        volume = pipewire.get_volume(node.node_id)
        if volume and (volume[0] < 0.99 or volume[1]):
            log.warning(
                "NOTE: Spotify app slider at %.0f%%%s -> recording will be quieter/silent. Keep it at 100%% "
                "(use SYSTEM volume to listen quietly), or run with --force-volume.",
                volume[0] * 100, " and muted" if volume[1] else "",
            )

    def _finish(self, song: Recording, *, over: bool) -> None:
        """Save what was recorded; once the song is over (not just paused), make it a FLAC."""
        out = save_reported(song, over=over)
        if out and over:
            self.flacs.add(song)
        elif out:
            log.info("Saved so far: %s", shown(out))

    def _cancel(self, song: Recording) -> None:
        """The program is being stopped while this song is the current one."""
        try:
            song.stop()
            if not (song.parts or song.file):
                return
            recorded, length = song.seconds(), song.track.length
            if not recorded:
                song.discard()  # the recorder was still waiting for Spotify's stream
                return
            if keep_when_stopped(recorded, length, recording=bool(song.parts)):
                if song.parts:
                    self._finish(song, over=True)
                else:
                    self.flacs.add(song)  # paused, and saved already
                return
            song.discard()
            log.info("Deleted %s: cut off by stopping%s.", song.name,
                     f" ({clock(recorded)} of {clock(length)})" if length else "")
        except Exception as e:  # noqa: BLE001 - whatever failed, what is left stays for the next start
            log.error("Could not tidy up %s (%s: %s).", song.name, type(e).__name__, e)

    def _close(self, *, cancelled: bool) -> None:
        song = self.song
        if song and cancelled:
            self._cancel(song)  # stopped on purpose: a song cut off by that is not kept
        elif song and song.parts:
            self._finish(song, over=True)  # the D-Bus connection is gone: keep what there is
        elif song:
            self.flacs.add(song)  # paused when the connection went: that file is finished now
        if self.volume.changed or self.routing.changed:
            for node in pipewire.spotify_nodes(self.config.target):  # in any state: it may be paused
                self.volume.restore(node)
                self.routing.restore(node)
        self.player.disconnect()
        self.flacs.wait()


class StreamWait:
    """A song's recorder waiting for Spotify's stream: since when, and what the log said about
    it. A wait the log mentions, it also reports the end of."""

    def __init__(self) -> None:
        self.since: float | None = None  # since when the stream has been missing (None: it is there)
        self.said = ""                   # what the log said about it: "", "waiting" or "still waiting"

    @property
    def waiting(self) -> bool:
        return self.since is not None

    def look_often(self) -> bool:
        """Whether to look for the stream every STREAM_CHECK seconds: for WAIT_FAST seconds."""
        return self.since is not None and time.monotonic() - self.since < WAIT_FAST

    def missing(self, *, recorder_started: bool) -> None:
        """Spotify's stream isn't there (yet); pw-record waits for it."""
        now = time.monotonic()
        if self.since is None:
            self.since, self.said = now, ""
        if recorder_started and not self.said:
            log.info("Spotify stream node not active yet, waiting...")
            self.said = "waiting"
        elif self.said == "waiting" and now - self.since >= WAIT_FAST:
            log.warning("Spotify stream node still not active after %.0f s. Is Spotify playing on another device? "
                        "Still waiting...", now - self.since)
            self.said = "still waiting"

    def found(self) -> None:
        """Spotify's stream is there."""
        if self.since is not None and self.said:
            log.info("Spotify stream node active now (after %.1f s).", time.monotonic() - self.since)
        self.reset()

    def reset(self) -> None:
        """Nothing waits for the stream (any more)."""
        self.since, self.said = None, ""


class VolumePin:
    """--force-volume: keep Spotify's own volume at 100% while recording; restore it at the end.
    (The per-app slider is applied before the recording; the system volume is not.)"""

    def __init__(self, *, enabled: bool) -> None:
        self.enabled = enabled
        self.original: tuple[float, bool] | None = None

    @property
    def changed(self) -> bool:
        return self.original is not None

    def pin(self, node: pipewire.Node) -> None:
        now = pipewire.get_volume(node.node_id) if self.enabled else None
        if now is None or now == (1.0, False):
            return
        pipewire.set_volume(node.node_id, 1.0)
        if self.original is None:
            self.original = now
            log.info("--force-volume: pinned spotify volume to 1.0 (was %s%s). Control listening level "
                     "with SYSTEM volume instead.", now[0], ", muted" if now[1] else "")

    def restore(self, node: pipewire.Node) -> None:
        if self.original is not None:
            pipewire.set_volume(node.node_id, self.original[0], muted=self.original[1])
            log.info("Restored spotify volume to %s.", self.original[0])


class Routing:
    """--reroute: play Spotify through the output chosen at the start, and put it back at the
    end. The recording taps the stream itself, so it is not affected."""

    def __init__(self, sink: pipewire.Sink | None) -> None:
        self.sink = sink
        self.moved: set[int | None] = set()  # the serials of the streams that got moved

    @property
    def enabled(self) -> bool:
        return self.sink is not None

    @property
    def changed(self) -> bool:
        return bool(self.moved)

    def apply(self, node: pipewire.Node) -> None:
        if self.sink is None or node.serial in self.moved:
            return
        pipewire.set_target(node.node_id, self.sink.name)
        self.moved.add(node.serial)
        log.info("Routed Spotify -> %s. The recording is not affected.", self.sink.description)

    def restore(self, node: pipewire.Node) -> None:
        if self.moved:
            pipewire.clear_target(node.node_id)
            log.info("Restored Spotify routing (back to the default output).")
