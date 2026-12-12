"""Whether stopping the program keeps the song that was playing."""

import unittest

from spotify_capture.session import clock, keep_when_stopped


class KeepWhenStoppedTest(unittest.TestCase):
    def test_cut_off_in_the_middle(self) -> None:
        self.assertFalse(keep_when_stopped(60, 200, recording=True))

    def test_stopped_in_the_last_seconds(self) -> None:
        self.assertTrue(keep_when_stopped(198, 200, recording=True))

    def test_four_seconds_short(self) -> None:
        self.assertFalse(keep_when_stopped(196, 200, recording=True))

    def test_paused_half_way(self) -> None:
        self.assertFalse(keep_when_stopped(60, 200, recording=False))

    def test_end_of_a_playlist(self) -> None:
        self.assertTrue(keep_when_stopped(199.5, 200, recording=False))

    def test_length_unknown(self) -> None:
        self.assertFalse(keep_when_stopped(60, 0, recording=True))
        self.assertTrue(keep_when_stopped(60, 0, recording=False))

    def test_clock(self) -> None:
        self.assertEqual(clock(225.9), "3:45")


if __name__ == "__main__":
    unittest.main()
