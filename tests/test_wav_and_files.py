"""WAV headers (as a crash leaves them), digital silence in them, cutting, and the file operations."""

import struct
import tempfile
import unittest
from pathlib import Path

from spotify_capture import wav
from spotify_capture.files import leftover_parts, new_part, publish

FRAME = 6  # bytes: 24-bit stereo


def write_wav(path: Path, frames: int, *, claimed: int | None = None) -> None:
    """A 24-bit stereo WAV at 44.1 kHz. claimed: the audio size its header states (0 when
    pw-record was killed before it could finish the file)."""
    audio = (bytes(range(256)) * (frames * FRAME // 256 + 1))[:frames * FRAME]
    size = len(audio) if claimed is None else claimed
    fmt = struct.pack("<HHIIHH", 1, 2, 44100, 44100 * FRAME, FRAME, 24)
    path.write_bytes(
        b"RIFF" + struct.pack("<I", 36 + size) + b"WAVE"
        + b"fmt " + struct.pack("<I", len(fmt)) + fmt
        + b"data" + struct.pack("<I", size) + audio
    )


def write_audio(path: Path, *pieces: tuple[str, float], claimed: int | None = None) -> None:
    """Like write_wav(), but made of ("sound", seconds) and ("silence", seconds): sound has no zero
    byte at all, silence is nothing but zeros."""
    audio = b"".join((bytes(range(1, 256)) * (round(s * 44100) * FRAME // 255 + 1))[:round(s * 44100) * FRAME]
                     if kind == "sound" else bytes(round(s * 44100) * FRAME) for kind, s in pieces)
    size = len(audio) if claimed is None else claimed
    fmt = struct.pack("<HHIIHH", 1, 2, 44100, 44100 * FRAME, FRAME, 24)
    path.write_bytes(b"RIFF" + struct.pack("<I", 36 + size) + b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
                     + b"data" + struct.pack("<I", size) + audio)


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def info(self, path: Path) -> wav.WavInfo:
        result = wav.read_info(path)
        if result is None:
            self.fail(f"{path.name} is not a WAV")
        return result


class WavTest(TempDirTest):
    def test_real_length_after_a_crash(self) -> None:
        path = self.dir / "a.wav"
        write_wav(path, 44100, claimed=0)
        self.assertEqual(self.info(path), wav.WavInfo(44, 44100 * FRAME, 44100 * FRAME, FRAME))
        self.assertAlmostEqual(self.info(path).seconds, 1.0)

    def test_repair(self) -> None:
        path = self.dir / "a.wav"
        write_wav(path, 100, claimed=0)
        with path.open("ab") as f:
            f.write(b"xy")  # a frame cut in half
        wav.repair(path)
        data = path.read_bytes()
        self.assertEqual(len(data), 44 + 100 * FRAME)
        self.assertEqual(struct.unpack("<I", data[4:8])[0], 36 + 100 * FRAME)
        self.assertEqual(struct.unpack("<I", data[40:44])[0], 100 * FRAME)

    def test_join(self) -> None:
        first, second, out = self.dir / "1.wav", self.dir / "2.wav", self.dir / "j.wav"
        write_wav(first, 100)
        write_wav(second, 50, claimed=0)
        wav.join({first: self.info(first), second: self.info(second)}, out, 0.0, 1.0)
        self.assertEqual(self.info(out).audio, 150 * FRAME)
        self.assertEqual(out.read_bytes()[44:], first.read_bytes()[44:] + second.read_bytes()[44:])
        self.assertEqual(struct.unpack("<I", out.read_bytes()[40:44])[0], 150 * FRAME, "the header says it too")

    def test_join_cuts(self) -> None:
        """Only what is between start and end, also across the parts; in whole frames."""
        first, second, out = self.dir / "1.wav", self.dir / "2.wav", self.dir / "j.wav"
        write_wav(first, 44100)
        write_wav(second, 44100, claimed=0)
        audio = first.read_bytes()[44:] + second.read_bytes()[44:]
        for start, end in ((0.25, 1.5), (1.25, 1.75), (0.5, 0.75), (0.1, 9.0)):
            with self.subTest(start=start, end=end):
                wav.join({first: self.info(first), second: self.info(second)}, out, start, end)
                a, b = round(start * 44100) * FRAME, min(round(end * 44100), 88200) * FRAME
                self.assertEqual(out.read_bytes()[44:], audio[a:b])


class SilenceTest(TempDirTest):
    """Digital silence: where it is, and where the last sound ends."""

    def test_first_silence(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.2), ("silence", 0.5), ("sound", 2.0), ("silence", 0.8))
        self.assertEqual(wav.first_silence(path, self.info(path), shortest=0.4, within=0.6), (0.2, 0.7))
        self.assertIsNone(wav.first_silence(path, self.info(path), shortest=0.6, within=0.6), "too short")
        self.assertIsNone(wav.first_silence(path, self.info(path), shortest=0.4, within=0.1), "begins too late")

    def test_in_whole_frames(self) -> None:
        """A frame that ends in zero bytes is still sound: the silence begins with the next frame."""
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.1), ("silence", 0.5), ("sound", 0.5))
        data = bytearray(path.read_bytes())
        data[44 + 4410 * FRAME - 2:44 + 4410 * FRAME] = b"\0\0"  # the last sound frame ends in zeros
        path.write_bytes(bytes(data))
        self.assertEqual(wav.first_silence(path, self.info(path), shortest=0.4, within=0.6), (0.1, 0.6))

    def test_after_a_point(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.2), ("silence", 0.5), ("sound", 2.0), ("silence", 0.8))
        self.assertEqual(wav.first_silence(path, self.info(path), shortest=0.4, within=2.0, after=1.0), (2.7, 3.5))
        self.assertIsNone(wav.first_silence(path, self.info(path), shortest=0.4, within=0.5, after=1.0), "begins too late")

    def test_long_enough_only_in_whole_frames(self) -> None:
        """Exactly 0.4 s of zero bytes, but not from the start of a frame: in whole frames it is shorter."""
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.2), ("sound", 1.0))
        data = bytearray(path.read_bytes())
        start = 44 + round(0.2 * 44100) * FRAME - 2
        data[start:start + round(0.4 * 44100) * FRAME] = bytes(round(0.4 * 44100) * FRAME)
        path.write_bytes(bytes(data))
        self.assertIsNone(wav.first_silence(path, self.info(path), shortest=0.4, within=0.6))

    def test_silence_at_the_start(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("silence", 0.45), ("sound", 1.0))
        self.assertEqual(wav.first_silence(path, self.info(path), shortest=0.4, within=0.6), (0.0, 0.45))

    def test_short_silences_are_passed_over(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.1), ("silence", 0.3), ("sound", 0.1), ("silence", 0.5), ("sound", 1))
        self.assertEqual(wav.first_silence(path, self.info(path), shortest=0.4, within=0.6), (0.5, 1.0))

    def test_last_sound(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 1.5), ("silence", 2.5), ("sound", 3.0), ("silence", 1.25))
        self.assertAlmostEqual(wav.last_sound(path, self.info(path), 99), 7.0)
        self.assertAlmostEqual(wav.last_sound(path, self.info(path), 5.0), 5.0, msg="only up to there")
        self.assertAlmostEqual(wav.last_sound(path, self.info(path), 3.0), 1.5, msg="further back than a second")

    def test_no_sound(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("silence", 3.5))
        self.assertEqual(wav.last_sound(path, self.info(path), 99), 0.0)
        self.assertIsNone(wav.first_silence(path, self.info(path), shortest=4, within=0.6))

    def test_a_long_silence_is_cut_short(self) -> None:
        path = self.dir / "a.wav"
        write_audio(path, ("sound", 0.1), ("silence", 9.0), ("sound", 1.0))
        begin, end = wav.first_silence(path, self.info(path), shortest=0.4, within=0.6) or (0, 0)
        self.assertEqual(begin, 0.1)
        self.assertTrue(2.5 < end < 9.1, end)

    def test_not_a_wav(self) -> None:
        path = self.dir / "zeros"
        path.write_bytes(bytes(100))
        self.assertIsNone(wav.read_info(path))
        with self.assertRaises(ValueError):
            wav.repair(path)


class FilesTest(TempDirTest):
    def test_new_parts_are_numbered(self) -> None:
        self.assertEqual(new_part(self.dir, "S").name, "S.wav.part1")
        self.assertEqual(new_part(self.dir, "S").name, "S.wav.part2")

    def test_new_parts_say_how_long_the_song_is(self) -> None:
        self.assertEqual(new_part(self.dir, "S", 225.9).name, "S.wav.part1-225900ms")
        self.assertEqual(new_part(self.dir, "S", 225.9).name, "S.wav.part2-225900ms")

    def test_leftover_parts(self) -> None:
        """Each song's parts in their order, with its length; other files are left alone."""
        for _ in range(11):
            new_part(self.dir, "B [Live]", 200.0)
        new_part(self.dir, "A")
        new_part(self.dir, "Odd.wav.part1-9ms", 61.2)
        for name in ("A.wav", "A.wav.join", "A.flac", "A.wav.partial", "A.wav.part1-x"):
            (self.dir / name).touch()
        self.assertEqual({song: [part.name for part in parts] for song, parts in leftover_parts(self.dir).items()}, {
            ("A", 0): ["A.wav.part1"],
            ("B [Live]", 200): [f"B [Live].wav.part{n}-200000ms" for n in range(1, 12)],
            ("Odd.wav.part1-9ms", 61.2): ["Odd.wav.part1-9ms.wav.part1-61200ms"],
        })

    def test_publish_never_overwrites(self) -> None:
        for n in range(3):
            source = self.dir / f"t{n}"
            source.write_text(str(n))
            publish(source, self.dir, "Song", ".flac")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["Song (2).flac", "Song (3).flac", "Song.flac"])
        self.assertEqual((self.dir / "Song (3).flac").read_text(), "2")


if __name__ == "__main__":
    unittest.main()
