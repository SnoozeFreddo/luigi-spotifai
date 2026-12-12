"""The Spotify Web API, for what the desktop app doesn't report: all artists of a song (the
app gives only the first), the release date and the ISRC.

It needs a Spotify developer app (see README.md). Only public catalogue data is read, with the
app's own credentials ("client credentials"): nothing about the user's account.
"""

import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from typing import Any

from spotify_capture.config import Credentials
from spotify_capture.track import TrackInfo

# the environment variables are for tests, which use a fake server
TOKEN_URL = os.environ.get("SPOTIFY_CAPTURE_TOKEN_URL", "https://accounts.spotify.com/api/token")
API_URL = os.environ.get("SPOTIFY_CAPTURE_API_URL", "https://api.spotify.com/v1")
TIMEOUT = 10
_TRACK_ID = re.compile(r"[0-9A-Za-z]{22}")
_TOKEN_PROBLEMS = {400: "client ID or secret is wrong", 401: "client ID or secret is wrong"}
_TRACK_PROBLEMS = {401: "Spotify did not accept the token", 403: "this app may not read songs",
                   404: "song not found", 429: "too many requests for now"}


class ApiError(Exception):
    """A lookup failed; the message says why in a few words."""


@dataclass(frozen=True)
class ApiTrack:
    """What a /tracks/{id} answer adds to what the app reports."""

    artists: tuple[str, ...]
    album_artists: tuple[str, ...]
    release_date: str
    isrc: str


def parse_track(data: dict[str, Any]) -> ApiTrack:
    try:
        album = data.get("album") or {}
        return ApiTrack(
            artists=tuple(str(a["name"]) for a in data["artists"] if a.get("name")),
            album_artists=tuple(str(a["name"]) for a in album.get("artists") or [] if a.get("name")),
            release_date=str(album.get("release_date") or ""),
            isrc=str((data.get("external_ids") or {}).get("isrc") or ""),
        )
    except (KeyError, TypeError, AttributeError) as e:
        raise ApiError(f"unexpected answer from Spotify ({type(e).__name__}: {e})") from e


class SpotifyApi:
    """A small client: one access token per instance, asked for when first needed."""

    def __init__(self, credentials: Credentials, token_url: str | None = None, api_url: str | None = None) -> None:
        self.credentials = credentials
        self.token_url = token_url or TOKEN_URL
        self.api_url = api_url or API_URL
        self._token: str | None = None

    def track(self, track_id: str) -> ApiTrack:
        if not _TRACK_ID.fullmatch(track_id):  # it goes into the URL: only a real id may
            raise ApiError(f"not a Spotify song id: {track_id!r}")
        request = urllib.request.Request(  # our own URL, with a checked id
            f"{self.api_url}/tracks/{track_id}", headers={"Authorization": f"Bearer {self._access_token()}"}
        )
        return parse_track(_call(request, _TRACK_PROBLEMS))

    def _access_token(self) -> str:
        if self._token is None:
            pair = f"{self.credentials.client_id}:{self.credentials.client_secret}".encode()
            request = urllib.request.Request(
                self.token_url,
                data=b"grant_type=client_credentials",
                headers={"Authorization": f"Basic {base64.b64encode(pair).decode()}",
                         "Content-Type": "application/x-www-form-urlencoded"},
            )
            token = _call(request, _TOKEN_PROBLEMS).get("access_token")
            if not isinstance(token, str) or not token:
                raise ApiError("Spotify sent no access token")
            self._token = token
        return self._token


def enrich(track: TrackInfo, api: SpotifyApi) -> TrackInfo:
    """The track with all its artists, its album artists, release date and ISRC."""
    found = api.track(track.spotify_id)
    return replace(
        track,
        artists=found.artists or track.artists,
        album_artists=found.album_artists or track.album_artists,
        release_date=found.release_date or track.release_date,
        isrc=found.isrc or track.isrc,
    )


def _call(request: urllib.request.Request, problems: dict[int, str]) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = json.loads(response.read(2_000_000))
    except urllib.error.HTTPError as e:
        raise ApiError(problems.get(e.code, f"HTTP error {e.code}")) from e
    except (OSError, http.client.HTTPException) as e:  # no network, timeout, connection reset ...
        raise ApiError(f"no connection to Spotify ({getattr(e, 'reason', e)})") from e
    except ValueError as e:
        raise ApiError("Spotify's answer was not JSON") from e
    if not isinstance(data, dict):
        raise ApiError("unexpected answer from Spotify")
    return data
