# Offline tests of tools/release_check.py, which decides in the release
# workflow whether a tag can become a release.
import contextlib
import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import release_check as rc  # noqa: E402

CHANGELOG = """# Changelog

Development happens on `develop`.

## 0.10.0 (unreleased)

* Not finished.

## 0.9.0

### Firmware

* First line of a long
  item, second line.
* Another item.

## 0.8.0

## 0.7.1

* The last section.
"""
SOURCE = '''#ifndef FW_VERSION
#define FW_VERSION      "MEL007-FW %s"
#endif
'''


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


class TagTest(unittest.TestCase):
    def test_plain_versions(self):
        self.assertEqual(rc.version_of("v0.5.0"), "0.5.0")
        self.assertEqual(rc.version_of("v10.20.30"), "10.20.30")

    def test_anything_else(self):
        for tag in ("", "v", "0.5.0", "v0.5", "v0.5.0.1", "vv0.5.0", "V0.5.0", "v0.5.0-rc1",
                    "v0.5.0\n", " v0.5.0", "v0.5.x", "v0x5x0", "v-1.5.0", "v0.5.0;id",
                    "v0.5.0$(id)", "v\u0660.\u0665.\u0660"):
            with self.subTest(tag=tag), self.assertRaises(rc.NotReady):
                rc.version_of(tag)


class ChangelogTest(unittest.TestCase):
    def test_section(self):
        self.assertEqual(rc.section(CHANGELOG, "0.9.0"),
                         "### Firmware\n\n* First line of a long\n  item, second line.\n"
                         "* Another item.")
        self.assertEqual(rc.section(CHANGELOG, "0.7.1"), "* The last section.")

    def refused(self, changelog, version, reason):
        with self.assertRaisesRegex(rc.NotReady, reason):
            rc.section(changelog, version)

    def test_unreleased(self):
        self.refused(CHANGELOG, "0.10.0", r'still says "## 0\.10\.0 \(unreleased\)"')

    def test_missing(self):
        # the dots are not wildcards, and a part of a version is not enough
        for version in ("0.5.0", "0.9", "9.0", "0.9.00", "0x9.0", "10.0"):
            with self.subTest(version=version):
                self.refused(CHANGELOG, version, "no section for")

    def test_empty(self):
        self.refused(CHANGELOG, "0.8.0", "is empty")

    def test_twice(self):
        self.refused(CHANGELOG + "\n## 0.9.0\n\n* Again.\n", "0.9.0", "2 sections")


class FirmwareVersionTest(unittest.TestCase):
    def test_is_found(self):
        self.assertEqual(rc.firmware_version(SOURCE % "0.5.0-dev"), "0.5.0-dev")
        with self.assertRaisesRegex(rc.NotReady, "no FW_VERSION"):
            rc.firmware_version("int main(void)")

    def test_same_as_the_tag(self):
        self.assertIsNone(rc.check_firmware("0.10.0", "0.10.0"))

    def test_older_gives_a_remark(self):
        for firmware in ("0.9.0", "0.9.9", "0.10.0"):
            with self.subTest(firmware=firmware):
                self.assertIn(firmware, rc.check_firmware(firmware, "0.10.1"))

    def test_newer_or_unfinished(self):
        for firmware, reason in (("0.10.2", "newer"), ("0.11.0", "newer"), ("1.0.0", "newer"),
                                 ("0.10.1-dev", "still"), ("0.9.0-dev", "still"), ("", "still")):
            with self.subTest(firmware=firmware), self.assertRaisesRegex(rc.NotReady, reason):
                rc.check_firmware(firmware, "0.10.1")


class NotesTest(unittest.TestCase):
    def test_wrapped_lines_are_joined(self):
        text = ("A paragraph\nof two lines.\n\n"
                "### Heading\ntext\n"
                "* item\n  goes on\n  - inner\n    goes on\n1. first\n   goes on\n2. second\n\n"
                "```\ncode   \n  stays\n* as it is\n```\nafter the\ncode\n\n"
                "| a | b |\n|---|---|\n| 1 | 2 |\nbelow\n")
        self.assertEqual(
            rc.release_notes(text, ""),
            "A paragraph of two lines.\n\n"
            "### Heading\ntext\n"
            "* item goes on\n  - inner goes on\n1. first goes on\n2. second\n\n"
            "```\ncode\n  stays\n* as it is\n```\nafter the code\n\n"
            "| a | b |\n|---|---|\n| 1 | 2 |\nbelow\n")

    def test_links_to_files(self):
        text = ("[a](docs/a.md) [b](docs/b.md#part) [c](https://example.org/c.md) "
                "[d](#below) [e](http://example.org)")
        base = "https://github.com/owner/repository/blob/v0.5.0"
        self.assertEqual(
            rc.release_notes(text, base),
            "[a](%s/docs/a.md) [b](%s/docs/b.md#part) [c](https://example.org/c.md) "
            "[d](#below) [e](http://example.org)\n" % (base, base))
        self.assertEqual(rc.release_notes(text, ""), text + "\n")


class ScriptTest(unittest.TestCase):
    def run_script(self, tag, firmware):
        """Returns exit code, output and the notes (None: not written)."""
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "firmware"))
            for path, content in (("CHANGELOG.md", CHANGELOG),
                                  ("firmware/main.c", SOURCE % firmware)):
                with open(os.path.join(root, path), "w", encoding="utf-8") as f:
                    f.write(content)
            notes = os.path.join(root, "notes.md")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = rc.main([tag, notes], root)
            if not os.path.exists(notes):
                return code, output.getvalue(), None
            with open(notes, encoding="utf-8") as f:
                return code, output.getvalue(), f.read()

    def test_release(self):
        self.assertEqual(self.run_script("v0.9.0", "0.9.0"),
                         (0, "", "### Firmware\n\n* First line of a long item, second line.\n"
                                 "* Another item.\n"))

    def test_release_without_new_firmware(self):
        code, output, notes = self.run_script("v0.9.0", "0.7.1")
        self.assertEqual(code, 0)
        self.assertRegex(output, r"^::notice::.*0\.7\.1.*\n$")
        self.assertIn("Another item", notes)

    def test_refused(self):
        for tag, firmware in (("v0.10.0", "0.10.0"), ("v0.9.0", "0.9.0-dev"),
                              ("v0.9.0", "0.10.0"), ("latest", "0.9.0")):
            with self.subTest(tag=tag, firmware=firmware):
                code, output, notes = self.run_script(tag, firmware)
                self.assertEqual((code, notes), (1, None))
                self.assertRegex(output, r"^::error::No release: .*\n$")


class RepositoryTest(unittest.TestCase):
    """The files of this repository have the form that the check expects.
    Better to find out here than when the tag is already public."""

    def test_firmware_version(self):
        self.assertRegex(rc.firmware_version(read("firmware", "main.c")),
                         r"^[0-9]+\.[0-9]+\.[0-9]+(-dev)?$")

    def test_changelog(self):
        changelog = read("CHANGELOG.md")
        finished = [line[3:] for line in changelog.splitlines()
                    if line.startswith("## ") and rc.numbers(line[3:])]
        self.assertIn("0.4.1", finished)
        for version in finished:
            with self.subTest(version=version):
                self.assertTrue(rc.section(changelog, version))


if __name__ == "__main__":
    unittest.main()
