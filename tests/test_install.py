# Tests for pi/install_mel007.sh. It runs in bash with stand-ins for every
# command that would change the system (sudo, systemctl, apt-get, ...) and
# with a temporary folder instead of /etc. Works on Linux and with Git Bash
# on Windows, skipped without a bash.
#
#   python -m unittest tests.test_install -v
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PI = os.path.join(ROOT, "pi")

# Bash functions win over programs with the same name. Each one writes its
# call to $CALLS and fails if the call matches the pattern $FAILS.
STAND_INS = r"""
call() {
    printf '%s\n' "$AS$*" >>"$CALLS"
    [[ -z $FAILS || "$*" != $FAILS ]]
}
sudo() { local AS="sudo "; "$@"; }
# These are real, but in the scripts they only ever work on /etc.
as_root() {
    [ -n "$AS" ] || printf 'without sudo: %s\n' "$*" >>"$CALLS"
    command "$@"
}
tee() { as_root tee "$@"; }
rm() { as_root rm "$@"; }
rmdir() { as_root rmdir "$@"; }
mkdir() { as_root mkdir "$@"; }
install() { as_root install "$@"; }
sed() { if [ "$1" = -i ]; then as_root sed "$@"; else command sed "$@"; fi; }

systemctl() { call systemctl "$@"; }
apt-get() { call apt-get "$@"; }
udevadm() { call udevadm "$@"; }
usermod() { call usermod "$@"; }
id() {
    case "$*" in
        -u) echo "${TEST_UID-1000}" ;;
        -un) echo pi ;;
        -nG) echo "${LOGIN_GROUPS-pi dialout}" ;;       # of this login
        "-nG pi") echo "${USER_GROUPS-pi dialout}" ;;   # in /etc/group
    esac
}
"""
RUN = 'source "$0" || exit 99; script=$1; shift; source "$script" "$@"'


def find_bash():
    names = [shutil.which("bash")]
    if os.name == "nt":
        # bash.exe in Windows or WindowsApps is WSL, which may have no Linux
        names = [n for n in names if n and "\\windows" not in n.lower()]
        names.append(os.path.join(os.environ.get("ProgramFiles", ""), "Git", "bin", "bash.exe"))
    for name in names:
        if name and os.path.exists(name):
            return name
    return None


BASH = find_bash()


def slashes(path):
    return path.replace("\\", "/") if os.name == "nt" else path


@unittest.skipUnless(BASH, "no bash")
class ScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.etc = os.path.join(self.tmp, "etc")
        for d in ("default", "systemd/system/multi-user.target.wants", "udev/rules.d"):
            os.makedirs(os.path.join(self.etc, d))
        self.stand_ins = self.write("stand_ins.sh", STAND_INS)
        self.calls_file = self.write("calls", "")
        self.make_klipperscreen("home/KlipperScreen", "home/.KlipperScreen-env")

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def make_klipperscreen(self, folder, env):
        self.write(folder + "/screen.py", "")
        os.chmod(self.write(env + "/bin/python", "#!/bin/sh\n"), 0o755)

    def script(self, name, *args, **env):
        """Runs a script from pi/, returns (exit code, stdout, stderr); the
        calls of the stand-ins are in self.calls."""
        self.write("calls", "")
        e = {k: v for k, v in os.environ.items() if not k.startswith(("KLIPPERSCREEN_", "MEL007_"))}
        e.update(HOME=slashes(os.path.join(self.tmp, "home")), CALLS=slashes(self.calls_file),
                 MEL007_TEST_ETC=slashes(self.etc), FAILS="", AS="")
        e.update(env)
        r = subprocess.run([BASH, "-c", RUN, slashes(self.stand_ins),
                            slashes(os.path.join(PI, name))] + list(args),
                           env=e, capture_output=True, encoding="utf-8", timeout=60)
        with open(self.calls_file, encoding="utf-8") as f:
            self.calls = f.read().splitlines()
        self.assertEqual([c for c in self.calls if c.startswith("without sudo")], [])
        return r.returncode, r.stdout, r.stderr

    def read(self, name):
        with open(os.path.join(self.etc, name), encoding="utf-8", newline="") as f:
            return f.read()

    def files(self):
        """All files below etc, with their contents."""
        found = {}
        for folder, _, names in os.walk(self.etc):
            for n in names:
                name = os.path.relpath(os.path.join(folder, n), self.etc)
                found[slashes(name)] = self.read(name)
        return found

    def settings(self):
        """/etc/default/mel007 the way systemd reads it: the last one counts."""
        lines = self.read("default/mel007").splitlines()
        return dict(n.split("=", 1) for n in lines if "=" in n and not n.startswith("#"))


UNITS = "systemd/system/"
XVFB = UNITS + "mel007-xvfb.service"
SCREEN = UNITS + "mel007-screen.service"
DROPIN = UNITS + "KlipperScreen.service.d/mel007.conf"
RULE = "udev/rules.d/99-mel007.rules"


class InstallTest(ScriptTest):
    def install(self, *args, **env):
        code, out, err = self.script("install_mel007.sh", *args, **env)
        self.assertEqual((code, err), (0, ""), out)
        return out

    def refuse(self, *args, **env):
        """The installer must give up before it changes anything."""
        before = self.files()
        code, out, err = self.script("install_mel007.sh", *args, **env)
        self.assertEqual((code, out), (1, ""), args)
        self.assertEqual(self.files(), before)
        self.assertEqual([c for c in self.calls if c.startswith("sudo")], [])
        return err

    def test_help(self):
        for arg in ("-h", "--help"):
            self.assertIn("usage: install_mel007.sh [port]", self.install(arg))
            self.assertEqual((self.calls, self.files()), ([], {}))

    def test_bad_arguments(self):
        for args, message in (
                (["--foo"], "unknown option: --foo"),
                (["/dev/serial0", "-r"], "unknown option: -r"),
                (["ttyUSB0"], "not a serial port: ttyUSB0"),
                (["/dev/"], "not a serial port: /dev/"),
                (["/dev/a b"], "cannot use this port name: /dev/a b"),
                (["--rotate"], "--rotate needs 0, 90, 180 or 270"),
                (["--rotate", "45"], "--rotate needs 0, 90, 180 or 270")):
            with self.subTest(args):
                self.assertIn(message, self.refuse(*args))

    def test_needs_klipperscreen_and_its_user(self):
        self.assertIn("not as root", self.refuse(TEST_UID="0"))
        self.assertIn("KlipperScreen not found", self.refuse(KLIPPERSCREEN_DIR="/nowhere"))

    def test_first_run(self):
        out = self.install()
        self.assertIn("Port: /dev/mel007, rotation: 0", out)
        self.assertNotIn("group dialout", out)
        files = self.files()
        self.assertEqual(set(files), {XVFB, SCREEN, DROPIN, RULE, "default/mel007"})
        for name in (XVFB, SCREEN):
            self.assertIn("\nUser=pi\n", files[name])
            # in the wrong section systemd would only warn and ignore it
            self.assertIn("\nStartLimitIntervalSec=0\n", files[name].split("[Service]")[0])
        self.assertRegex(files[SCREEN], r'python3 -u /.*/pi/mel007_screen\.py run ')
        self.assertRegex(files[DROPIN], r'\nExecStart=\nExecStart=/.*/home/\.KlipperScreen-env/'
                                        r'bin/python /.*/home/KlipperScreen/screen\.py\n')
        with open(os.path.join(PI, "99-mel007.rules"), encoding="utf-8", newline="") as f:
            self.assertEqual(files[RULE], f.read())
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/mel007", "MEL007_ROTATE": "0",
                                           "MEL007_SIZE": "480x320", "MEL007_ARGS": ""})
        self.assertIn("sudo systemctl enable mel007-xvfb.service mel007-screen.service",
                      self.calls)

    def test_running_it_again_keeps_the_settings(self):
        self.install("/dev/serial0", "--rotate", "90")
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/serial0", "MEL007_ROTATE": "90",
                                           "MEL007_SIZE": "320x480", "MEL007_ARGS": ""})
        self.write("etc/default/mel007",
                   self.read("default/mel007").replace("ARGS=", 'ARGS="--fps 15"'))
        self.write("etc/" + SCREEN, "old")
        before = self.files()
        self.assertIn("Port: /dev/serial0, rotation: 90", self.install())
        self.assertEqual(self.files()["default/mel007"], before["default/mel007"])
        self.assertIn("ExecStart=", self.read(SCREEN))

        self.install("--rotate", "180")
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/serial0", "MEL007_ROTATE": "180",
                                           "MEL007_SIZE": "480x320",
                                           "MEL007_ARGS": '"--fps 15"'})


class UninstallTest(ScriptTest):
    def uninstall(self, **env):
        code, out, err = self.script("install_mel007.sh", "--uninstall", **env)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("Removed", out)
        return out

    def test_removes_everything(self):
        self.script("install_mel007.sh", "/dev/serial0")
        settings = self.read("default/mel007")
        for unit in ("mel007-xvfb.service", "mel007-screen.service"):   # systemctl enable
            self.write("etc/" + UNITS + "multi-user.target.wants/" + unit, "")
        out = self.uninstall()
        self.assertEqual(self.files(), {"default/mel007": settings})
        self.assertFalse(os.path.exists(os.path.join(self.etc, os.path.dirname(DROPIN))))
        self.assertEqual(self.calls, [
            "sudo systemctl stop mel007-screen.service mel007-xvfb.service",
            "sudo systemctl daemon-reload",
            "sudo systemctl reset-failed mel007-screen.service mel007-xvfb.service",
            "sudo udevadm control --reload-rules",
            "sudo udevadm trigger --subsystem-match=tty",
            "sudo systemctl restart KlipperScreen.service"])
        for left in ("sudo rm /etc/default/mel007", "~/.config/mel007", "apt-get remove xvfb",
                     "gpasswd -d pi dialout", "[update_manager mel007-screen]"):
            self.assertIn(left, out)
        self.uninstall(FAILS="systemctl *mel007*")      # again: systemd knows no such units

    def test_only_some_parts_left(self):
        other = UNITS + "KlipperScreen.service.d/other.conf"
        self.write("etc/" + other, "[Service]\n")
        self.write("etc/" + DROPIN, "")
        self.write("etc/" + UNITS + "multi-user.target.wants/mel007-screen.service", "")
        self.uninstall(FAILS="systemctl *mel007*")
        self.assertEqual(set(self.files()), {other})

    def test_klipperscreen_is_gone_too(self):
        out = self.uninstall(FAILS="systemctl restart *")
        self.assertIn("KlipperScreen.service did not start", out)

    def test_a_step_fails(self):
        # without udev only the name /dev/mel007 stays until the next unplugging
        self.uninstall(FAILS="udevadm *")
        self.assertEqual(self.calls[-1], "sudo systemctl restart KlipperScreen.service")
        # while systemd has the old settings, a restart would not help
        code, out, err = self.script("install_mel007.sh", "--uninstall",
                                     FAILS="systemctl daemon-reload")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("KlipperScreen may be stopped. Run this again.", err)


if __name__ == "__main__":
    unittest.main()
