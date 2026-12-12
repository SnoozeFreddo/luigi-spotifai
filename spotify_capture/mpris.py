"""The Spotify app over D-Bus (MPRIS): connecting, reading what plays, and change signals."""

import asyncio
import contextlib
from typing import Any

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

SPOTIFY = "org.mpris.MediaPlayer2.spotify"
PATH = "/org/mpris/MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
PROPERTIES = "org.freedesktop.DBus.Properties"
TIMEOUT = 5.0  # seconds for every call: a stuck bus or app must not block Ctrl+C


def unwrap(value: Any) -> Any:
    """Plain Python values instead of D-Bus Variants."""
    while isinstance(value, Variant):
        value = value.value
    if isinstance(value, dict):
        return {key: unwrap(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [unwrap(item) for item in value]
    return value


class SpotifyPlayer:
    """One connection to the session bus, following the Spotify app. Spotify's change signals
    set the wake event, which cuts the poll interval short: otherwise up to a second of every
    song would end up at the end of the previous file."""

    def __init__(self, wake: asyncio.Event) -> None:
        self.wake = wake
        self.bus: MessageBus | None = None
        self.props: Any = None  # the proxy for the Properties interface (methods made at runtime)

    @property
    def connected(self) -> bool:
        return self.bus is not None and self.bus.connected

    async def connect(self) -> None:
        """Connect and subscribe to Spotify's change signals; raises if Spotify isn't there."""
        bus = MessageBus()
        try:
            await asyncio.wait_for(bus.connect(), TIMEOUT)
            node = await bus.introspect(SPOTIFY, PATH, timeout=TIMEOUT)
            self.props = bus.get_proxy_object(SPOTIFY, PATH, node).get_interface(PROPERTIES)
            bus.add_message_handler(self._on_message)
            rule = f"type='signal',sender='{SPOTIFY}',path='{PATH}',interface='{PROPERTIES}'"
            await asyncio.wait_for(bus.call(Message(
                destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus", member="AddMatch", signature="s", body=[rule],
            )), TIMEOUT)
        except BaseException:
            with contextlib.suppress(Exception):
                bus.disconnect()
            raise
        self.bus = bus

    async def get(self, name: str) -> Any:
        """A property of Spotify's player (Metadata, PlaybackStatus, ...)."""
        return unwrap(await asyncio.wait_for(self.props.call_get(PLAYER, name), TIMEOUT))

    def disconnect(self) -> None:
        if self.bus is not None:
            with contextlib.suppress(Exception):
                self.bus.disconnect()

    def _on_message(self, msg: Message) -> None:
        if msg.message_type is MessageType.SIGNAL and msg.path == PATH and msg.member == "PropertiesChanged":
            self.wake.set()
