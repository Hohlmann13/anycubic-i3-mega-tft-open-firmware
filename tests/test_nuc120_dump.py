import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import nuc120_dump as nd  # noqa: E402

UNLOCKED_CONFIG0 = 0xF8FFFFFF      # LOCK=1, CBS=1 (erased-style defaults)


def full_log(config0=UNLOCKED_CONFIG0, skip=None):
    lines = ["# PDID 10012008"]
    for name, (start, size) in nd.REGIONS.items():
        for addr in range(start, start + size, 4):
            if addr == skip:
                continue
            if name == "config":
                value = config0 if addr == start else 0xFFFFFFFF
            elif name == "aprom" and addr == 0:
                value = 0x20000800              # initial SP
            elif name == "aprom" and addr == 4:
                value = 0x000000C1              # reset handler, Thumb
            else:
                value = addr & 0xFFFFFFFF
            lines.append("%08x %08x" % (addr, value))
    return "\n".join(lines) + "\n"


class ParseTest(unittest.TestCase):
    def test_parses_words_and_skips_comments(self):
        words = nd.parse_words("# x\n00000000 20000800\n00000004 000000c1\n")
        self.assertEqual(words, {0: 0x20000800, 4: 0xC1})

    def test_rejects_conflicting_duplicate(self):
        with self.assertRaises(ValueError):
            nd.parse_words("00000000 00000001\n00000000 00000002\n")

    def test_rejects_unaligned_address(self):
        with self.assertRaises(ValueError):
            nd.parse_words("00000002 00000001\n")

    def test_missing_word_is_reported(self):
        words = nd.parse_words("00000000 00000001\n")
        with self.assertRaises(ValueError):
            nd.region_image(words, 0, 8)


class Config0Test(unittest.TestCase):
    def test_lock_and_boot_bits(self):
        self.assertEqual(nd.decode_config0(0xFFFFFFFD)["LOCK"], 0)
        self.assertEqual(nd.decode_config0(0xFFFFFF7F)["CBS"], 0)
        self.assertEqual(nd.decode_config0(0xF8FFFFFF)["CFOSC"], 0)


class VectorTest(unittest.TestCase):
    def test_plausible_table(self):
        aprom = struct.pack("<II", 0x20000800, 0xC1) + b"\0" * 56
        self.assertEqual(nd.check_vectors(aprom), [])

    def test_all_ff_is_flagged(self):
        self.assertTrue(nd.check_vectors(b"\xff" * 64))

    def test_even_reset_vector_is_flagged(self):
        aprom = struct.pack("<II", 0x20000800, 0xC0) + b"\0" * 56
        self.assertTrue(nd.check_vectors(aprom))


class ConvertTest(unittest.TestCase):
    def run_convert(self, folder):
        with contextlib.redirect_stdout(io.StringIO()):
            return nd.convert(folder)

    def make_run(self, folder, log, ahb=True):
        with open(os.path.join(folder, "isp_words.txt"), "w") as f:
            f.write(log)
        if ahb:
            image = nd.region_image(nd.parse_words(log), 0, 0x8000)
            with open(os.path.join(folder, "aprom_ahb.bin"), "wb") as f:
                f.write(image)

    def test_full_unlocked_run_is_ok(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_run(d, full_log())
            self.assertTrue(self.run_convert(d))
            for name, (_, size) in nd.REGIONS.items():
                self.assertEqual(
                    os.path.getsize(os.path.join(d, name + ".bin")), size)

    def test_locked_config_is_not_ok(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_run(d, full_log(config0=0xFFFFFFFD))
            self.assertFalse(self.run_convert(d))

    def test_missing_second_read_is_not_ok(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_run(d, full_log(), ahb=False)
            self.assertFalse(self.run_convert(d))

    def test_incomplete_log_raises(self):
        with tempfile.TemporaryDirectory() as d:
            self.make_run(d, full_log(skip=0x00100FFC), ahb=False)
            with self.assertRaises(ValueError):
                self.run_convert(d)

    def test_never_overwrites_different_image(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ldrom.bin"), "wb") as f:
                f.write(b"old")
            self.make_run(d, full_log())
            with self.assertRaises(ValueError):
                self.run_convert(d)
            with open(os.path.join(d, "ldrom.bin"), "rb") as f:
                self.assertEqual(f.read(), b"old")

    def test_compare_detects_difference(self):
        with tempfile.TemporaryDirectory() as a, \
                tempfile.TemporaryDirectory() as b:
            self.make_run(a, full_log())
            self.make_run(b, full_log().replace(
                "0001f000 0001f000", "0001f000 deadbeef"))
            self.run_convert(a)
            self.run_convert(b)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(nd.compare(a, b))
                self.assertTrue(nd.compare(a, a))


if __name__ == "__main__":
    unittest.main()
