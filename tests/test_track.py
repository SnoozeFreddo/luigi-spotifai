"""TrackInfo: reading Spotify's metadata, and the file names made from it."""

import unittest

from spotify_capture.track import TrackInfo, sanitize

META = {
    "mpris:trackid": "/com/spotify/track/58gUKI5wmuUTjWHUQF1Qo3",
    "xesam:url": "https://open.spotify.com/track/58gUKI5wmuUTjWHUQF1Qo3",
    "xesam:title": "An Iha Mini - Mixed",
    "xesam:artist": ["Natasa Theodoridou"],
    "xesam:album": "Greek Love Non Stop Mix By Nikos Halkousis",
    "xesam:albumArtist": ["Nikos Halkousis"],
    "xesam:trackNumber": 8,
    "xesam:discNumber": 1,
    "mpris:length": 27_540_000,
    "mpris:artUrl": "https://i.scdn.co/image/ab67616d0000b273",
}


class FromMprisTest(unittest.TestCase):
    def test_reads_what_spotify_sends(self) -> None:
        track = TrackInfo.from_mpris(META)
        self.assertEqual(track.title, "An Iha Mini - Mixed")
        self.assertEqual(track.artists, ("Natasa Theodoridou",))
        self.assertEqual(track.album_artists, ("Nikos Halkousis",))
        self.assertEqual((track.track_number, track.disc_number), (8, 1))
        self.assertAlmostEqual(track.length, 27.54)
        self.assertEqual(track.spotify_id, "58gUKI5wmuUTjWHUQF1Qo3")
        self.assertFalse(track.is_ad)
        self.assertTrue(track.complete)

    def test_several_artists(self) -> None:
        track = TrackInfo.from_mpris({**META, "xesam:artist": ["A", "B"]})
        self.assertEqual(track.artist, "A, B")
        self.assertEqual(track.file_name, "A, B - An Iha Mini - Mixed")

    def test_title_and_artist_missing(self) -> None:
        track = TrackInfo.from_mpris({"xesam:url": "https://open.spotify.com/track/x", "xesam:artist": [""]})
        self.assertFalse(track.complete)
        self.assertEqual(track.file_name, "unknown - unknown")
        self.assertEqual(track.label, "unknown - unknown")

    def test_ads(self) -> None:
        track = TrackInfo.from_mpris({"mpris:trackid": "/com/spotify/ad/1", "xesam:title": "Buy", "xesam:artist": ["Shop"]})
        self.assertTrue(track.is_ad)
        self.assertEqual(track.file_name, "_ad_Shop - Buy")
        self.assertEqual(track.label, "Shop - Buy  [AD]")
        self.assertEqual(track.spotify_id, "")

    def test_only_web_links_for_the_cover(self) -> None:
        self.assertEqual(TrackInfo.from_mpris({**META, "mpris:artUrl": "file:///etc/passwd"}).art_url, "")

    def test_bad_numbers_become_zero(self) -> None:
        track = TrackInfo.from_mpris({**META, "xesam:trackNumber": "x", "mpris:length": -5})
        self.assertEqual((track.track_number, track.length), (0, 0.0))

    def test_round_trip_through_a_dict(self) -> None:
        track = TrackInfo.from_mpris(META)
        self.assertEqual(TrackInfo.from_dict(track.to_dict()), track)

    def test_merged_keeps_what_the_newer_info_leaves_out(self) -> None:
        merged = TrackInfo.from_mpris(META).merged(TrackInfo.from_mpris({**META, "mpris:length": 0, "xesam:album": "B"}))
        self.assertAlmostEqual(merged.length, 27.54)
        self.assertEqual(merged.album, "B")


class FileNameTest(unittest.TestCase):
    def test_forbidden_characters(self) -> None:
        self.assertEqual(sanitize('AC/DC: "Live"?', 100), "AC_DC_ _Live__")

    def test_nothing_left(self) -> None:
        self.assertEqual(sanitize(" ...", 100), "unknown")

    def test_long_names_fit_in_255_bytes(self) -> None:
        name = TrackInfo(title="東京事変" * 40, artists=("Кино" * 40, "B")).file_name
        self.assertLessEqual(len(name.encode()), 222)
        self.assertLessEqual(len(f"{name} (incomplete) (99).wav.part99".encode()), 255)


if __name__ == "__main__":
    unittest.main()
