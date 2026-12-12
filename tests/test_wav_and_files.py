"""WAV headers (as a crash leaves them) and the file operations."""

import struct
import tempfile
import unittest
from pathlib import Path

from spotify_capture import wav
from spotify_capture.files import new_part, publish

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
        self.assertEqual(self.info(path), wav.WavInfo(44, 44100 * FRAME, 44100 * FRAME))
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
        wav.join({first: self.info(first), second: self.info(second)}, out)
        self.assertEqual(self.info(out).audio, 150 * FRAME)
        self.assertEqual(out.read_bytes()[44:], first.read_bytes()[44:] + second.read_bytes()[44:])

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

    def test_publish_never_overwrites(self) -> None:
        for n in range(3):
            source = self.dir / f"t{n}"
            source.write_text(str(n))
            publish(source, self.dir, "Song", ".flac")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["Song (2).flac", "Song (3).flac", "Song.flac"])
        self.assertEqual((self.dir / "Song (3).flac").read_text(), "2")


if __name__ == "__main__":
    unittest.main()
