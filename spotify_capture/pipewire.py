"""The PipeWire command-line tools: Spotify's stream, the audio outputs, volume and routing,
and pw-record.

Every call has a timeout. Outside data is not trusted: a tool that fails, is missing or says
something unexpected means "nothing there", and the recording goes on.
"""

import contextlib
import ctypes
import json
import re
import signal
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

_LIBC = ctypes.CDLL(None)
_PR_SET_PDEATHSIG = 1


class Node(NamedTuple):
    node_id: int
    serial: int | None  # PipeWire reuses ids; only the serial tells a new stream from an old one
    state: str | None
    rate: int | None    # the stream's own sample rate (44100 for Spotify)


class Sink(NamedTuple):
    """The output that Spotify is to play through (--reroute)."""

    name: str         # node.name: stays the same after a restart, unlike the id
    description: str  # as the menu showed it


def spotify_nodes(target: str) -> list[Node]:
    """Spotify's playback streams."""
    try:
        nodes = []
        for obj in dump():
            info = obj.get("info") or {}
            props = info.get("props") or {}
            name = str(props.get("node.name", ""))
            if obj.get("type") == "PipeWire:Interface:Node" and ("spotify" in name.lower() or name == target) and str(
                props.get("media.class", "")
            ).startswith("Stream/Output"):
                fmt = (info.get("params") or {}).get("Format") or [{}]
                nodes.append(Node(obj["id"], props.get("object.serial"), info.get("state"), fmt[0].get("rate")))
    except Exception:  # noqa: BLE001 - outside data: any problem means "no stream"
        return []
    return nodes


def set_target(node_id: int, sink: str) -> None:
    """Ask WirePlumber to move this stream to the given output, live. The output is given by
    name on purpose: WirePlumber remembers a target given by id on disk, so after a crash
    Spotify would stay on the silent output for good."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["pw-metadata", str(node_id), "target.object", sink, "String"],
                       capture_output=True, timeout=5, check=False)


def set_param(object_id: int, param: str, value: dict[str, Any]) -> None:
    """Set a parameter of a PipeWire object, e.g. the Profile or Route of a sound card. Whether
    it worked is for the caller to check: some take a moment."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["pw-cli", "set-param", str(object_id), param, json.dumps(value)],
                       capture_output=True, timeout=5, check=False)


def clear_target(node_id: int) -> None:
    """Undo set_target (and what older versions of this program made WirePlumber remember)."""
    for key in ("target.object", "target.node"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["pw-metadata", "-d", str(node_id), key], capture_output=True, timeout=5, check=False)


def get_volume(node_id: int) -> tuple[float, bool] | None:
    """(volume, muted) of a node, or None if it can't be read."""
    try:
        out = subprocess.run(["wpctl", "get-volume", str(node_id)],
                             capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"Volume:\s*([0-9.]+)", out)
    return (float(match.group(1)), "MUTED" in out) if match else None


def set_volume(node_id: int, volume: float, *, muted: bool = False) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["wpctl", "set-volume", str(node_id), str(volume)], capture_output=True, timeout=5, check=False)
        subprocess.run(["wpctl", "set-mute", str(node_id), "1" if muted else "0"],
                       capture_output=True, timeout=5, check=False)


def record(path: Path, target: str, rate: int | None) -> subprocess.Popen[bytes]:
    """Start pw-record on Spotify's stream, writing a 24-bit WAV."""
    # dont-fallback + linger: if Spotify's stream goes away, wait for it to come back
    # (by default pw-record gets connected to the microphone instead)
    cmd = ["pw-record", "--format", "s24", "-P", "{ node.dont-fallback=true node.linger=true }"]
    if rate:
        cmd += ["--rate", str(rate)]  # the stream's own rate, instead of pw-record's 48000
    cmd += ["--target", target, str(path)]
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        process_group=0,  # Ctrl+C in the terminal is for this program; it stops pw-record itself
        preexec_fn=_stop_with_parent,  # noqa: PLW1509 - safe: this program has no threads
    )


def _stop_with_parent() -> None:
    """Runs in pw-record before it starts: have it stopped (and its file finished) even if
    this program gets killed."""
    _LIBC.prctl(_PR_SET_PDEATHSIG, signal.SIGINT)


def dump() -> list[dict[str, Any]]:
    """Everything PipeWire has (pw-dump). Raises if PipeWire can't be asked."""
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10, check=False).stdout
    return json.loads(out)
