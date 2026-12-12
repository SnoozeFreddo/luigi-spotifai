"""--reroute: the PC's audio outputs, and switching a sound card over to one of them for the run.

A sound card's outputs are its ports (PipeWire calls them routes). The Xonar Essence STX, say,
has "Analog Output / Speaker", "Analog Output / Headphones 1" and "/ Headphones 2", and
"Digital Output (S/PDIF)". Only the ports of the card's active profile have a sink that Spotify
can play through: the Xonar can't play through its analog outputs and its S/PDIF at once. So,
as GNOME's sound settings do, choosing a port of another profile switches the card to that
profile for the run, and back at the end. WirePlumber is told not to save the switch, and a
note in the captures folder lets the next start put the card back if the program died.

Sinks that aren't a card's port (virtual ones, a card in Pro Audio mode) are offered as they
are. Outside data is not trusted: what can't be read is left out.
"""

import contextlib
import itertools
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from spotify_capture import pipewire
from spotify_capture.files import fsync_dir

log = logging.getLogger(__name__)

NOTE_NAME = ".reroute-card.json"  # in the captures folder while a card is switched over
WAIT = 5.0                        # seconds a card gets to switch
CHECK = 0.05                      # seconds between looks at it
SETTLE = 0.3                      # seconds for WirePlumber to set ports of its own after a change


class SwitchError(Exception):
    """A sound card didn't switch. The message says what didn't happen."""


@dataclass(frozen=True)
class Port:
    """An output port of a sound card, and the profile to play through it with."""

    card_id: int  # the card's object id: it changes after a restart
    card: str     # the card's device.name: it stays the same
    index: int    # the port's route index
    device: int   # card.profile.device: which of the card's sinks the port belongs to
    profile: int  # the active profile if it has the port, else the best one that has it


@dataclass(frozen=True)
class Output:
    """One line of the --reroute menu."""

    label: str
    sink: str | None = None   # the sink's node name, when it plays through this already
    default: bool = False     # the output that new streams play through
    port: Port | None = None  # set when the card has to be switched over first


@dataclass(frozen=True)
class _Card:
    """A sound card as pw-dump shows it."""

    id: int
    name: str
    description: str
    profile: int | None               # the active profile's index
    profiles: dict[int, dict[str, Any]]
    routes: list[dict[str, Any]]
    active: dict[int, int]            # card.profile.device -> the index of its active route


def list_outputs() -> list[Output]:
    """The PC's audio outputs, sorted by label; [] if PipeWire can't be asked."""
    try:
        return outputs_from(pipewire.dump())
    except Exception:  # noqa: BLE001 - outside data: any problem means "no outputs"
        return []


def outputs_from(objects: list[dict[str, Any]]) -> list[Output]:
    """The menu's outputs from what pw-dump says: every output port of every sound card, and
    the sinks that aren't one."""
    sinks = _sinks(objects)
    default = _default_sink(objects)
    found: list[tuple[Output, str]] = []  # with a name that tells two equal labels apart
    covered: set[str] = set()             # sinks that a port stands for
    for card in _cards(objects):
        for route in card.routes:
            if route.get("direction") != "Output" or route.get("available") == "no":
                continue
            use = _profile_for(card, route)
            if use is None:
                continue
            profile, device = use
            label = f"{card.description}: {_printable(str(route.get('description') or route.get('name')))}"
            sink = _sink_of(sinks, card.id, device)
            if sink and profile == card.profile and card.active.get(device) == route.get("index"):
                covered.add(sink)
                nick = str(sinks[sink].get("node.nick") or "")
                if nick.casefold() not in label.casefold():  # for HDMI: the TV or monitor
                    label = f"{label} ({_printable(nick)})"
                found.append((Output(label, sink=sink, default=sink == default), sink))
            else:
                port = Port(card.id, card.name, int(route["index"]), device, profile)
                found.append((Output(label, port=port), str(route.get("name"))))
    for name, props in sinks.items():
        if name not in covered:
            found.append((Output(_label(props), sink=name, default=name == default), name))
    count = Counter(output.label for output, _ in found)
    labelled = [replace(o, label=f"{o.label} ({key})") if count[o.label] > 1 else o for o, key in found]
    return sorted(labelled, key=lambda output: (output.label.casefold(), output.label))


class CardSwitch:
    """Switches a sound card over to the port chosen for --reroute, and back at the end."""

    def __init__(self, folder: Path) -> None:
        self.note = folder / NOTE_NAME
        self.saved: dict[str, Any] | None = None  # how the card was: what restore() puts back

    def apply(self, output: Output) -> pipewire.Sink:
        """Make Spotify able to play through the output; the sink to send it to. Raises
        SwitchError, with the card put back, if the card doesn't switch."""
        if output.port is None:
            if output.sink is None:
                raise SwitchError(f"{output.label} has no sink")
            return pipewire.Sink(output.sink, output.label)
        port = output.port
        card, _ = _look(port.card)
        if card is None:
            raise SwitchError(f"{output.label} is not there any more")
        saved = _state(card)
        try:
            self._write_note(saved)
        except OSError as e:
            raise SwitchError(f"can't note down how {card.description} is set up ({e})") from e
        self.saved = saved
        try:
            sink = self._switch(card, port, output.label)
        except SwitchError:
            self.restore()
            raise
        profile = card.profiles.get(port.profile, {})
        log.info("Switched %s over to %s (profile: %s) for the recording. It switches back when the "
                 "program stops.", card.description, output.label.removeprefix(f"{card.description}: "),
                 profile.get("description") or profile.get("name"))
        return pipewire.Sink(sink, output.label)

    def restore(self) -> None:
        """Put the card back the way it was, if it was switched over."""
        if self.saved is None:
            return
        saved, self.saved = self.saved, None
        if _put_back(saved):
            self.note.unlink(missing_ok=True)

    def restore_after_crash(self) -> None:
        """The program died while a card was switched over: put it back now."""
        self.note.with_name(f"{self.note.name}.tmp").unlink(missing_ok=True)  # it died while noting
        try:
            saved = json.loads(self.note.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.note.unlink(missing_ok=True)  # unreadable: nothing to go by
            return
        log.info("Last time %s stayed switched over for --reroute. Switching it back:",
                 saved.get("description", "a sound card") if isinstance(saved, dict) else "a sound card")
        if not isinstance(saved, dict) or _put_back(saved):
            self.note.unlink(missing_ok=True)

    def _switch(self, card: _Card, port: Port, label: str) -> str:
        """Switch the card's profile (if needed) and port; the node name of the sink."""
        name = label.removeprefix(f"{card.description}: ")
        if card.profile != port.profile:
            pipewire.set_param(card.id, "Profile", {"index": port.profile, "save": False})
            _wait(port.card, lambda c, _: c.profile == port.profile,
                  f"{card.description} didn't switch to the profile for {name}")
            with contextlib.suppress(SwitchError):  # WirePlumber picks a port of its own: ours comes after
                _wait(port.card, lambda c, _: port.device in c.active, "", WAIT / 3)
        for _ in range(3):  # WirePlumber may still set a port of its own: then set ours again
            pipewire.set_param(card.id, "Route", {"index": port.index, "device": port.device, "save": False})
            with contextlib.suppress(SwitchError):
                _wait(port.card, lambda c, _: c.active.get(port.device) == port.index, "", WAIT / 3)
                time.sleep(SETTLE)
                now, _ = _look(port.card)
                if now and now.active.get(port.device) == port.index:
                    break
        else:
            raise SwitchError(f"{card.description} didn't switch to {name}")
        _, objects = _wait(port.card, lambda c, objs: _sink_of(_sinks(objs), c.id, port.device) is not None,
                           f"{name} on {card.description} has no sink")
        sink = _sink_of(_sinks(objects), card.id, port.device)
        if sink is None:  # _wait made sure there is one
            raise SwitchError(f"{name} on {card.description} has no sink")
        return sink

    def _write_note(self, saved: dict[str, Any]) -> None:
        """Note how the card was, safely on the disk, before anything changes."""
        temp = self.note.with_name(f"{self.note.name}.tmp")
        temp.write_text(json.dumps(saved), encoding="utf-8")
        with open(temp, "rb") as f:
            os.fsync(f.fileno())
        temp.replace(self.note)
        fsync_dir(self.note.parent)


def _put_back(saved: dict[str, Any]) -> bool:
    """Switch a card back to the profile and ports it had. False if that didn't work: then the
    note stays, for the next start to try again."""
    description = str(saved.get("description", "the sound card"))
    changed = False
    try:
        card, _ = _look(saved["card"])
        if card is None:
            log.info("%s is not there any more; when it is back, it starts as it was.", description)
            return True
        index = next((i for i, p in card.profiles.items() if p.get("name") == saved["profile"]), None)
        if index is None:
            raise SwitchError(f"it has no profile {saved['profile']!r} any more")
        if card.profile != index:
            pipewire.set_param(card.id, "Profile", {"index": index, "save": False})
            changed = True
            _wait(saved["card"], lambda c, _: c.profile == index, "the profile didn't switch back")
            time.sleep(SETTLE)  # let WirePlumber pick its ports for the profile first
        for name, device in saved["routes"]:
            card, _ = _look(saved["card"])
            route = next((r for r in card.routes if r.get("name") == name), None) if card else None
            if card is None or route is None or card.active.get(device) == route.get("index"):
                continue
            pipewire.set_param(card.id, "Route", {"index": route["index"], "device": device, "save": False})
            changed = True
            _wait(saved["card"], lambda c, _, d=device, i=route["index"]: c.active.get(d) == i,
                  f"the port {name!r} didn't switch back")
    except (SwitchError, KeyError, TypeError, ValueError) as e:
        log.warning("Could not switch %s back (%s). Please set it in the sound settings.", description, e)
        return False
    profile = saved.get("profile_description") or saved.get("profile")
    if changed:
        log.info("Switched %s back to %s.", description, profile)
    else:
        log.info("%s is as it was (%s).", description, profile)
    return True


def _state(card: _Card) -> dict[str, Any]:
    """How a card is now, by name (ids change after a restart): its profile and active ports."""
    profile = card.profiles.get(card.profile, {}) if card.profile is not None else {}
    names = {route.get("index"): route.get("name") for route in card.routes}
    return {
        "card": card.name,
        "description": card.description,
        "profile": profile.get("name"),
        "profile_description": profile.get("description") or profile.get("name"),
        "routes": [[names[index], device] for device, index in card.active.items() if names.get(index)],
    }


def _wait(name: str, ready: Callable[[_Card, list[dict[str, Any]]], bool],
          what: str, seconds: float | None = None) -> tuple[_Card, list[dict[str, Any]]]:
    """Look at the card every CHECK seconds until ready(card, objects); SwitchError(what) if
    that takes longer than the seconds given (WAIT by default)."""
    end = time.monotonic() + (WAIT if seconds is None else seconds)
    while True:
        card, objects = _look(name)
        if card is not None and ready(card, objects):
            return card, objects
        if time.monotonic() > end:
            raise SwitchError(what)
        time.sleep(CHECK)


def _look(name: str) -> tuple[_Card | None, list[dict[str, Any]]]:
    """The card with this device.name as it is now, and all of pw-dump; (None, []) if it can't be read."""
    try:
        objects = pipewire.dump()
        return next((card for card in _cards(objects) if card.name == name), None), objects
    except Exception:  # noqa: BLE001 - outside data: try again, or give up after WAIT
        return None, []


def _cards(objects: list[dict[str, Any]]) -> list[_Card]:
    """The sound cards (Audio/Device objects) with their profiles and ports."""
    cards = []
    for obj in objects:
        info = obj.get("info") or {}
        props = info.get("props") or {}
        if obj.get("type") != "PipeWire:Interface:Device" or props.get("media.class") != "Audio/Device":
            continue
        params = info.get("params") or {}
        profile = next((p.get("index") for p in params.get("Profile") or [] if isinstance(p, dict)), None)
        cards.append(_Card(
            id=obj["id"],
            name=str(props.get("device.name") or ""),
            description=_printable(str(props.get("device.description") or props.get("device.name") or obj["id"])),
            profile=profile if isinstance(profile, int) else None,
            profiles={p["index"]: p for p in params.get("EnumProfile") or []
                      if isinstance(p, dict) and isinstance(p.get("index"), int)},
            routes=[r for r in params.get("EnumRoute") or []
                    if isinstance(r, dict) and isinstance(r.get("index"), int)],
            active={r["device"]: r["index"] for r in params.get("Route") or []
                    if isinstance(r, dict) and isinstance(r.get("device"), int) and isinstance(r.get("index"), int)},
        ))
    return cards


def _profile_for(card: _Card, route: dict[str, Any]) -> tuple[int, int] | None:
    """The profile to play through this port with, and the card.profile.device of its sink: the
    active profile if it has the port; else the one that keeps most of what the card does now
    (its input, say), then the one the card ranks highest. None if no usable profile has it."""
    devices = {d for d in route.get("devices") or [] if isinstance(d, int)}
    now = _profile_devices(card.profiles.get(card.profile, {})) if card.profile is not None else set()
    best: tuple[tuple[bool, int, int], int, int] | None = None
    for index in route.get("profiles") or []:
        profile = card.profiles.get(index)
        if profile is None or profile.get("available") == "no" or profile.get("name") == "off":
            continue
        sink = devices & _profile_devices(profile, "Audio/Sink")
        if not sink:
            continue
        priority = profile.get("priority")
        kept = len(now & _profile_devices(profile))
        rank = (index == card.profile, kept, priority if isinstance(priority, int) else 0)
        if best is None or rank > best[0]:
            best = (rank, index, min(sink))
    return (best[1], best[2]) if best else None


def _profile_devices(profile: dict[str, Any], media_class: str | None = None) -> set[int]:
    """The card.profile.devices of a profile, or only those of one media class. pw-dump lists
    them as [count, ["Audio/Sink", 1, "card.profile.devices", [6]], ...]."""
    found: set[int] = set()
    for item in profile.get("classes") or []:
        if not isinstance(item, list) or not item or (media_class and item[0] != media_class):
            continue
        for key, value in itertools.pairwise(item):
            if key == "card.profile.devices" and isinstance(value, list):
                found.update(v for v in value if isinstance(v, int))
    return found


def _sinks(objects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The sinks there are now: their properties by node name."""
    found = {}
    for obj in objects:
        props = (obj.get("info") or {}).get("props") or {}
        name = props.get("node.name")
        media_class = str(props.get("media.class", ""))
        if (
            obj.get("type") == "PipeWire:Interface:Node"
            and isinstance(name, str)
            and name
            and (media_class.startswith("Audio/Sink") or media_class == "Audio/Duplex")
        ):
            found[name] = props
    return found


def _sink_of(sinks: dict[str, dict[str, Any]], card_id: int, device: int) -> str | None:
    """The node name of a card's sink for one card.profile.device, if it is there."""
    return next((name for name, props in sinks.items()
                 if str(props.get("device.id")) == str(card_id)
                 and str(props.get("card.profile.device")) == str(device)), None)


def _label(props: dict[str, Any]) -> str:
    """What the sound settings call a sink, and its nickname if that says more."""
    label = str(props.get("node.description") or props.get("node.nick") or props["node.name"])
    nick = str(props.get("node.nick") or "")
    if nick.casefold() not in label.casefold():
        label = f"{label} - {nick}"
    return _printable(label)


def _printable(text: str) -> str:
    """The names come from the devices: control characters would mess up the terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _default_sink(objects: list[dict[str, Any]]) -> str | None:
    """Node name of the output that new streams play through (WirePlumber's "default" metadata)."""
    for obj in objects:
        props = obj.get("props") or {}
        if obj.get("type") != "PipeWire:Interface:Metadata" or props.get("metadata.name") != "default":
            continue
        for entry in obj.get("metadata") or []:
            if entry.get("key") == "default.audio.sink":
                value = entry.get("value")
                if isinstance(value, str):  # pw-dump gives JSON as JSON; just in case it is text
                    with contextlib.suppress(ValueError):
                        value = json.loads(value)
                name = value.get("name") if isinstance(value, dict) else None
                return name if isinstance(name, str) else None
    return None
