"""What Spotify says about a song (TrackInfo), and the file name made from it."""

import re
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, Self

_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SONG = re.compile(r"[/:](track|episode|local)[/:]")  # anything else is an ad
_TRACK_ID = re.compile(r"(?:open\.spotify\.com/track/|spotify:track:|/com/spotify/track/)([0-9A-Za-z]{22})")


def sanitize(text: str, max_bytes: int) -> str:
    """Make text safe as part of a file name. The limit is in bytes because Linux allows
    255 bytes per name, and an umlaut or a Japanese character takes 2-3 of them."""
    text = _FORBIDDEN.sub("_", text).strip(" .")
    return text.encode(errors="ignore")[:max_bytes].decode(errors="ignore").rstrip(" .") or "unknown"


@dataclass(frozen=True)
class TrackInfo:
    """One song as Spotify describes it. An empty field means Spotify didn't say."""

    ref: str = ""                    # changes when the song changes (xesam:url or mpris:trackid)
    title: str = ""
    artists: tuple[str, ...] = ()
    album: str = ""
    album_artists: tuple[str, ...] = ()
    track_number: int = 0
    disc_number: int = 0
    length: float = 0.0              # seconds
    art_url: str = ""                # the album cover (http or https only)
    url: str = ""                    # the song's Spotify link
    release_date: str = ""           # from the Web API
    isrc: str = ""                   # from the Web API
    is_ad: bool = False

    @classmethod
    def from_mpris(cls, meta: dict[str, Any]) -> Self:
        """From the Metadata property of Spotify's MPRIS interface."""
        art = str(meta.get("mpris:artUrl") or "")
        return cls(
            ref=str(meta.get("xesam:url") or meta.get("mpris:trackid") or ""),
            title=str(meta.get("xesam:title") or ""),
            artists=_names(meta.get("xesam:artist")),
            album=str(meta.get("xesam:album") or ""),
            album_artists=_names(meta.get("xesam:albumArtist")),
            track_number=_number(meta.get("xesam:trackNumber")),
            disc_number=_number(meta.get("xesam:discNumber")),
            length=_number(meta.get("mpris:length")) / 1e6,
            art_url=art if art.startswith(("https://", "http://")) else "",  # never a local file:// one
            url=str(meta.get("xesam:url") or ""),
            is_ad=not _SONG.search(f"{meta.get('mpris:trackid', '')} {meta.get('xesam:url', '')}"),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """The opposite of to_dict() (for the job files of the FLAC helper)."""
        known = {f.name for f in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        for key in ("artists", "album_artists"):
            values[key] = tuple(values.get(key, ()))
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def merged(self, newer: Self) -> Self:
        """This info, updated with what the newer info says (Spotify sometimes leaves fields out)."""
        return replace(self, **{f.name: getattr(newer, f.name) for f in fields(self) if getattr(newer, f.name)})

    @property
    def artist(self) -> str:
        return ", ".join(self.artists)

    @property
    def complete(self) -> bool:
        """Title and artist are known (they can arrive a moment after the song starts)."""
        return bool(self.title and self.artists)

    @property
    def label(self) -> str:
        """How the song is shown in the log."""
        return f"{self.artist or 'unknown'} - {self.title or 'unknown'}" + ("  [AD]" if self.is_ad else "")

    @property
    def file_name(self) -> str:
        """'Artist - Title', safe for a file name and at most 222 bytes long. That leaves room
        for ' (incomplete) (99).wav.part99' within the 255 bytes Linux allows."""
        artist = sanitize(self.artist, 100)
        title = sanitize(self.title, 215 - len(artist.encode()))
        return f"{'_ad_' if self.is_ad else ''}{artist} - {title}"

    @property
    def spotify_id(self) -> str:
        """The song's id in Spotify's catalogue; '' for ads, episodes and local files."""
        match = _TRACK_ID.search(f"{self.url} {self.ref}")
        return match.group(1) if match else ""


def _names(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, list) else [value]
    return tuple(name for name in (str(item) for item in items if item) if name.strip())


def _number(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0
