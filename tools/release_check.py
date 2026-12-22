#!/usr/bin/env python3
# Decides whether a tag can become a release, and writes the release notes:
#
#   python tools/release_check.py v0.5.0 notes.md [--files URL]
#
# * The tag is a plain version: v0.5.0, not v0.5.0-rc1.
# * CHANGELOG.md has a finished section for it: "## 0.5.0", while
#   "## 0.5.0 (unreleased)" is what the heading says during development.
# * FW_VERSION in firmware/main.c is no development version and not newer than
#   the tag. Older is fine: a release may leave the firmware as it is.
#
# The section of the changelog becomes the notes. .github/workflows/release.yml
# runs this before it makes a draft.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Markdown: what never continues the line above it (list item, heading, quote,
# table), and what the line below never continues (heading, table)
NEW_LINE = re.compile(r" *([*+-] |[0-9]+\. |#+ |>|\|)")
ONE_LINE = re.compile(r" *(#+ |\|)")


class NotReady(Exception):
    """The reason why this must not become a release yet."""


def numbers(version):
    """(0, 5, 0) for "0.5.0"; None if it is not a plain version."""
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", version)
    return tuple(int(number) for number in match.groups()) if match else None


def version_of(tag):
    if not tag.startswith("v") or not numbers(tag[1:]):
        raise NotReady("the tag %r is not a version like v1.2.3" % tag)
    return tag[1:]


def section(changelog, version):
    """The text below the heading "## <version>"."""
    parts = re.split(r"^## +(.*)$", changelog, flags=re.MULTILINE)
    found = [(title.strip(), text.strip()) for title, text in zip(parts[1::2], parts[2::2])
             if title.split()[:1] == [version]]
    if not found:
        raise NotReady("CHANGELOG.md has no section for %s" % version)
    if len(found) > 1:
        raise NotReady("CHANGELOG.md has %d sections for %s" % (len(found), version))
    title, text = found[0]
    if title != version:
        raise NotReady('CHANGELOG.md still says "## %s", a release needs "## %s"'
                       % (title, version))
    if not text:
        raise NotReady("the section for %s in CHANGELOG.md is empty" % version)
    return text


def firmware_version(source):
    """What the display reports, without the name: "0.5.0" or "0.5.0-dev"."""
    match = re.search(r'^#define +FW_VERSION +"MEL007-FW ([^"]*)"', source, re.MULTILINE)
    if not match:
        raise NotReady("firmware/main.c has no FW_VERSION")
    return match.group(1)


def check_firmware(firmware, version):
    """Returns a remark for the person who makes the release, or None."""
    if not numbers(firmware):
        raise NotReady("FW_VERSION in firmware/main.c is still %s" % firmware)
    if numbers(firmware) > numbers(version):
        raise NotReady("FW_VERSION in firmware/main.c is %s, newer than the tag" % firmware)
    if numbers(firmware) < numbers(version):
        return ("the display will still report firmware %s. That is right only if this "
                "release does not change the firmware." % firmware)
    return None


def release_notes(text, files):
    """The section as it has to look on the release page. GitHub shows every
    line break there, so wrapped lines are joined again, and links to files
    of the repository need their whole address."""
    lines = []
    in_code = joinable = False
    for line in text.splitlines():
        fence = line.lstrip().startswith("```")
        verbatim = in_code or fence or not line.strip()
        if joinable and not verbatim and not NEW_LINE.match(line):
            lines[-1] += " " + line.strip()
            continue
        lines.append(line.rstrip())
        in_code ^= fence
        joinable = not verbatim and not ONE_LINE.match(line)
    notes = "\n".join(lines) + "\n"
    if files:
        notes = re.sub(r"\]\((?!#|[a-z]+:)", lambda _: "](%s/" % files.rstrip("/"), notes)
    return notes


def main(arguments=None, root=ROOT):
    parser = argparse.ArgumentParser(description="Checks a tag and writes the release notes.")
    parser.add_argument("tag", help="v1.2.3")
    parser.add_argument("notes", help="file for the release notes")
    parser.add_argument("--files", metavar="URL", default="",
                        help="where the files of the tag are, for links in the notes")
    args = parser.parse_args(arguments)

    def read(*path):
        with open(os.path.join(root, *path), encoding="utf-8") as f:
            return f.read()

    # "::error::" and "::notice::" make GitHub show the line on the page of the run
    try:
        version = version_of(args.tag)
        text = section(read("CHANGELOG.md"), version)
        remark = check_firmware(firmware_version(read("firmware", "main.c")), version)
    except NotReady as reason:
        print("::error::No release: %s" % reason)
        return 1
    if remark:
        print("::notice::%s" % remark)
    with open(args.notes, "w", encoding="utf-8", newline="\n") as f:
        f.write(release_notes(text, args.files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
