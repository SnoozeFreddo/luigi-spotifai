"""The Web API client, against a fake Spotify on 127.0.0.1."""

import base64
import json
import unittest

from spotify_capture.config import Credentials
from spotify_capture.spotify_api import ApiError, SpotifyApi, enrich, parse_track
from spotify_capture.track import TrackInfo
from tests.fake_web import FakeWeb, closed_port_url

SONG_ID = "58gUKI5wmuUTjWHUQF1Qo3"
ANSWER = {
    "name": "An Iha Mini - Mixed",
    "artists": [{"name": "Natasa Theodoridou"}, {"name": "Nikos Halkousis"}],
    "album": {"artists": [{"name": "Nikos Halkousis"}], "release_date": "2023-06-02"},
    "external_ids": {"isrc": "GRA012300001"},
}
TOKEN = (200, json.dumps({"access_token": "tok", "token_type": "Bearer", "expires_in": 3600}).encode())


def api_for(web: FakeWeb) -> SpotifyApi:
    return SpotifyApi(Credentials("id", "secret"), token_url=f"{web.url}/token", api_url=f"{web.url}/v1")


class ParseTest(unittest.TestCase):
    def test_answer(self) -> None:
        found = parse_track(ANSWER)
        self.assertEqual(found.artists, ("Natasa Theodoridou", "Nikos Halkousis"))
        self.assertEqual(found.album_artists, ("Nikos Halkousis",))
        self.assertEqual((found.release_date, found.isrc), ("2023-06-02", "GRA012300001"))

    def test_odd_answer(self) -> None:
        with self.assertRaises(ApiError):
            parse_track({"artists": "nope"})


class ClientTest(unittest.TestCase):
    def test_lookup(self) -> None:
        with FakeWeb({"/token": TOKEN, f"/v1/tracks/{SONG_ID}": (200, json.dumps(ANSWER).encode())}) as web:
            api = api_for(web)
            self.assertEqual(api.track(SONG_ID).artists, ("Natasa Theodoridou", "Nikos Halkousis"))
            api.track(SONG_ID)
        method, path, headers, body = web.requests[0]
        self.assertEqual((method, path, body), ("POST", "/token", b"grant_type=client_credentials"))
        self.assertEqual(headers["Authorization"], f"Basic {base64.b64encode(b'id:secret').decode()}")
        self.assertEqual(web.requests[1][2]["Authorization"], "Bearer tok")
        self.assertEqual([r[1] for r in web.requests].count("/token"), 1, "the token is asked for once")

    def test_wrong_credentials(self) -> None:
        with FakeWeb({"/token": (400, b'{"error": "invalid_client"}')}) as web, self.assertRaises(ApiError) as caught:
            api_for(web).track(SONG_ID)
        self.assertEqual(str(caught.exception), "client ID or secret is wrong")

    def test_song_not_found(self) -> None:
        with FakeWeb({"/token": TOKEN}) as web, self.assertRaises(ApiError) as caught:
            api_for(web).track(SONG_ID)
        self.assertEqual(str(caught.exception), "song not found")

    def test_no_connection(self) -> None:
        url = closed_port_url()
        with self.assertRaises(ApiError) as caught:
            SpotifyApi(Credentials("id", "secret"), token_url=url, api_url=url).track(SONG_ID)
        self.assertIn("no connection", str(caught.exception))

    def test_only_real_ids_go_into_the_url(self) -> None:
        with FakeWeb({"/token": TOKEN}) as web:
            with self.assertRaises(ApiError):
                api_for(web).track("../../me")
            self.assertEqual(web.requests, [])

    def test_enrich(self) -> None:
        track = TrackInfo(title="An Iha Mini - Mixed", artists=("Natasa Theodoridou",),
                          url=f"https://open.spotify.com/track/{SONG_ID}")
        with FakeWeb({"/token": TOKEN, f"/v1/tracks/{SONG_ID}": (200, json.dumps(ANSWER).encode())}) as web:
            full = enrich(track, api_for(web))
        self.assertEqual(full.file_name, "Natasa Theodoridou, Nikos Halkousis - An Iha Mini - Mixed")
        self.assertEqual((full.release_date, full.isrc), ("2023-06-02", "GRA012300001"))


if __name__ == "__main__":
    unittest.main()
