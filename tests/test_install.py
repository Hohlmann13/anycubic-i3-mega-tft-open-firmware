# Tests for pi/install_mel007.sh and pi/mel007_flash.sh. The scripts run in
# bash with stand-ins for every command that would change the system (sudo,
# systemctl, apt-get, ...) and with a temporary folder instead of /etc. Works
# on Linux and with Git Bash on Windows, skipped without a bash.
#
#   python -m unittest tests.test_install -v
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PI = os.path.join(ROOT, "pi")

# Bash functions win over programs with the same name. Each one writes its
# call to $CALLS and fails if the call matches the pattern $FAILS.
STAND_INS = r"""
umask "${TEST_UMASK-022}"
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
chmod() { as_root chmod "$@"; }
sed() { if [ "$1" = -i ]; then as_root sed "$@"; else command sed "$@"; fi; }

systemctl() {
    call systemctl "$@" || return 1
    case "$1" in
        show) echo "${LOAD_STATE-loaded}" ;;
        is-active) echo "${ACTIVE-inactive}"; [ "$ACTIVE" = active ] ;;
    esac
}
apt-get() { call apt-get "$@"; }
dpkg-query() {
    case " ${INSTALLED-xvfb python3-numpy python3-serial python3-xlib xdotool} " in
        *" ${*: -1} "*) printf installed ;;
        *) return 1 ;;
    esac
}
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
flock() { if [ -n "$REAL_FLOCK" ]; then command flock "$@"; else call flock "$@"; fi; }
systemd-run() {     # --quiet --collect --working-directory=DIR COMMAND...
    call systemd-run "${@/"$SRC"/SRC}" || return 1
    # like systemd: on its own, without the open files of the script
    if [ -n "$REAL_FLOCK" ]; then
        (cd "${3#*=}" && exec "${@:4}") 9<&- >/dev/null 2>&1 &
    fi
}
sleep() { :; }
python3() {
    [ -z "$SIGNAL" ] || kill "-$SIGNAL" $$
    call python3 "${@:2}"           # without the path of mel007_host.py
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
    pi = PI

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
                 MEL007_TEST_ETC=slashes(self.etc), FAILS="", SIGNAL="", REAL_FLOCK="", AS="")
        e.update(env)
        r = subprocess.run([BASH, "-c", RUN, slashes(self.stand_ins),
                            slashes(os.path.join(self.pi, name))] + list(args),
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
        """/etc/default/mel007 the way systemd reads it: the last one counts,
        blanks around names and values do not."""
        lines = [n.strip() for n in self.read("default/mel007").splitlines()]
        pairs = [n.split("=", 1) for n in lines if "=" in n and n[0] not in "#;"]
        return {key.strip(): value.strip() for key, value in pairs}


UNITS = "systemd/system/"
XVFB = UNITS + "mel007-xvfb.service"
SCREEN = UNITS + "mel007-screen.service"
DROPIN = UNITS + "KlipperScreen.service.d/mel007.conf"
RULE = "udev/rules.d/99-mel007.rules"
RESTART = ("sudo systemctl restart mel007-xvfb.service KlipperScreen.service "
           "mel007-screen.service")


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
        self.assertIn("no KlipperScreen.service", self.refuse(LOAD_STATE="not-found"))
        self.assertIn("KlipperScreen not found", self.refuse(KLIPPERSCREEN_DIR="/nowhere"))

    def test_first_run(self):
        out = self.install(INSTALLED="python3-numpy")
        self.assertIn("Port: /dev/mel007, rotation: 0", out)
        self.assertNotIn("group dialout", out)
        files = self.files()
        self.assertEqual(set(files), {XVFB, SCREEN, DROPIN, RULE, "default/mel007"})
        for name in (XVFB, SCREEN):
            self.assertIn("\nUser=pi\n", files[name])
            # in the wrong section systemd would only warn and ignore it
            self.assertIn("\nStartLimitIntervalSec=0\n", files[name].split("[Service]")[0])
        self.assertRegex(files[SCREEN], r'python3 -u "/.*/pi/mel007_screen\.py" run ')
        self.assertRegex(files[DROPIN], r'\nExecStart=\nExecStart="/.*/home/\.KlipperScreen-env/'
                                        r'bin/python" "/.*/home/KlipperScreen/screen\.py"\n')
        with open(os.path.join(PI, "99-mel007.rules"), encoding="utf-8", newline="") as f:
            self.assertEqual(files[RULE], f.read())
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/mel007", "MEL007_ROTATE": "0",
                                           "MEL007_SIZE": "480x320", "MEL007_ARGS": ""})
        self.assertIn("sudo apt-get install -y xvfb python3-serial python3-xlib xdotool",
                      self.calls)
        self.assertEqual(self.calls[-3:], [
            "sudo systemctl daemon-reload",
            "sudo systemctl enable mel007-xvfb.service mel007-screen.service", RESTART])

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
        self.assertFalse([c for c in self.calls if "apt-get" in c])     # all there: no network

        self.install("--rotate", "180")
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/serial0", "MEL007_ROTATE": "180",
                                           "MEL007_SIZE": "480x320",
                                           "MEL007_ARGS": '"--fps 15"'})

    def test_settings_of_an_older_version(self):
        self.write("etc/default/mel007", "MEL007_PORT=/dev/a\nMEL007_PORT=/dev/b\nMEL007_ARGS=")
        self.assertIn("Port: /dev/b, rotation: 0", self.install())
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/b", "MEL007_ARGS": "",
                                           "MEL007_ROTATE": "0", "MEL007_SIZE": "480x320"})
        self.install("/dev/x|y&z")
        self.assertEqual(self.settings()["MEL007_PORT"], "/dev/x|y&z")

    def test_blanks_in_the_settings(self):
        text = (" MEL007_PORT = /dev/ttyUSB0 \n\tMEL007_ROTATE=90\t\nMEL007_SIZE =320x480\n"
                "MEL007_ARGS=\n")
        self.write("etc/default/mel007", text)
        self.assertIn("Port: /dev/ttyUSB0, rotation: 90 (see", self.install())
        self.assertEqual(self.read("default/mel007"), text)
        self.install("/dev/serial0")
        self.assertEqual(self.settings(), {"MEL007_PORT": "/dev/serial0", "MEL007_ROTATE": "90",
                                           "MEL007_SIZE": "320x480", "MEL007_ARGS": ""})

    @unittest.skipIf(os.name == "nt", "no file modes")
    def test_strict_umask(self):
        def mode(name):
            return os.stat(os.path.join(self.etc, name)).st_mode & 0o777
        self.install(TEST_UMASK="077")
        self.assertEqual({mode(name) for name in self.files()}, {0o644})
        self.assertEqual(mode(os.path.dirname(DROPIN)), 0o755)
        os.chmod(os.path.join(self.etc, "default/mel007"), 0o600)   # from an older version
        self.install(TEST_UMASK="077")
        self.assertEqual(mode("default/mel007"), 0o644)

    def test_no_network(self):
        before = self.files()
        code, _, err = self.script("install_mel007.sh", INSTALLED="", FAILS="apt-get *")
        self.assertNotEqual(code, 0)
        self.assertIn("KlipperScreen runs as before", err)
        self.assertEqual(self.files(), before)
        self.assertFalse([c for c in self.calls if "systemctl restart" in c])

    def test_stops_half_way(self):
        code, _, err = self.script("install_mel007.sh", FAILS="udevadm control *")
        self.assertNotEqual(code, 0)
        self.assertIn("--uninstall", err)
        self.assertNotIn(DROPIN, self.files())      # so KlipperScreen is as it was
        self.assertFalse([c for c in self.calls if "systemctl restart" in c])

    def test_unusual_paths(self):
        odd, env = "a b & 100% $x $$ ${x} 'y' \u00fc", "c d & 100% \u00fc"
        if os.name != "nt":
            odd += " \\ \" |"
            env += " |"
        self.make_klipperscreen(odd + "/ks", env + "/env")
        shutil.copytree(PI, os.path.join(self.tmp, odd, "pi"))
        self.pi = os.path.join(self.tmp, odd, "pi")
        out = self.install(KLIPPERSCREEN_DIR=slashes(os.path.join(self.tmp, odd, "ks")),
                           KLIPPERSCREEN_VENV=slashes(os.path.join(self.tmp, env, "env")))
        # as in systemd.syntax ("Quoting"), systemd.unit ("Specifiers") and
        # systemd.service ("Command lines")
        quoted = odd.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        quoted = quoted.replace("$", "$$")
        self.assertIn('/%s/pi/mel007_screen.py" run ' % quoted, self.read(SCREEN))
        self.assertIn('/%s/env/bin/python" "' % env.replace("%", "%%"), self.read(DROPIN))
        self.assertIn('/%s/ks/screen.py"\n' % quoted, self.read(DROPIN))
        # the commands it prints, as a shell reads them
        commands = re.findall(r"(?:python3|Firmware:) +(.*/mel007_\w+\.(?:py|sh)) ", out)
        self.assertEqual(len(commands), 3)
        for command in commands:
            word = subprocess.run([BASH, "-c", "printf %s " + command], capture_output=True,
                                  encoding="utf-8").stdout
            self.assertRegex(word, "^/.*/%s/pi/mel007_[a-z]+[.](py|sh)$" % re.escape(odd))

    def test_paths_that_systemd_refuses(self):
        for name in ("it's", "a$b") + (() if os.name == "nt" else ('a"b', "a\\b")):
            with self.subTest(name):
                self.make_klipperscreen("ks", name + "/env")
                err = self.refuse(KLIPPERSCREEN_DIR=slashes(os.path.join(self.tmp, "ks")),
                                  KLIPPERSCREEN_VENV=slashes(os.path.join(self.tmp, name, "env")))
                self.assertIn("systemd cannot start", err)
                self.assertIn("/%s/env" % name, err)

    def test_group_dialout(self):
        out = self.install(USER_GROUPS="pi tty", LOGIN_GROUPS="pi tty")
        self.assertIn("sudo usermod -a -G dialout pi", self.calls)
        self.assertIn("reboot", out)
        # second run before the reboot: in the group, but this login is older
        out = self.install(LOGIN_GROUPS="pi tty")
        self.assertFalse([c for c in self.calls if "usermod" in c])
        self.assertIn("reboot", out)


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
                     "gpasswd -d pi dialout", "[update_manager mel007-screen]",
                     "[include mel007_macros.cfg]"):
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


class FlashTest(ScriptTest):
    # The script holds a lock on itself. systemd waits for it and then starts
    # the service: test_real_lock tries that part.
    ORDER = ("sudo systemd-run --quiet --collect --working-directory=SRC "
             "flock mel007_flash.sh systemctl start mel007-screen.service")
    STOP = "sudo systemctl stop mel007-screen.service"

    def setUp(self):
        super().setUp()
        self.image = slashes(self.write("mel007.bin", "image"))

    def flash(self, *args, **env):
        code, _, err = self.script("mel007_flash.sh", *args, **env)
        return code, err, [c for c in self.calls if not c.startswith(("flock", "systemctl is-"))]

    def test_stops_the_service_and_starts_it_again(self):
        # systemd takes these settings, a shell would try to run "15"
        self.write("etc/default/mel007", 'MEL007_ARGS=--fps 15\n MEL007_PORT = "/dev/x" \n')
        done = ["python3 /dev/x flash " + self.image, "python3 /dev/x ping"]
        for state in ("active", "activating"):
            self.assertEqual(self.flash(self.image, ACTIVE=state),
                             (0, "", [self.ORDER, self.STOP] + done))
        for state in ("inactive", "failed"):
            self.assertEqual(self.flash(self.image, ACTIVE=state), (0, "", done))

    def test_port(self):
        self.assertEqual(self.flash(self.image)[2][0], "python3 /dev/mel007 flash " + self.image)
        self.assertEqual(self.flash(self.image, "/dev/y")[2][0],
                         "python3 /dev/y flash " + self.image)

    def test_failed_update(self):
        code, _, calls = self.flash(self.image, ACTIVE="active", FAILS="python3 *")
        self.assertEqual((code, calls), (1, [self.ORDER, self.STOP,
                                             "python3 /dev/mel007 flash " + self.image]))

    def test_interrupted_update(self):
        for signal in ("INT", "TERM", "HUP", "KILL"):
            code, _, calls = self.flash(self.image, ACTIVE="active", SIGNAL=signal)
            self.assertNotEqual(code, 0, signal)
            self.assertEqual(calls, [self.ORDER, self.STOP], signal)

    def test_service_stays_if_systemd_does_not_take_the_order(self):
        code, _, calls = self.flash(self.image, ACTIVE="active", FAILS="systemd-run *")
        self.assertEqual((code, calls), (1, [self.ORDER]))

    def test_checks_come_before_the_service_is_stopped(self):
        for args, code, message in (([], 2, "usage"), (["--foo"], 2, "usage"), (["-h"], 0, ""),
                                    ([self.image, "--foo"], 2, "usage"),
                                    ([self.image, "ttyUSB0"], 2, "usage"),
                                    (["nothing.bin"], 1, "nothing.bin")):
            got, err, calls = self.flash(*args, ACTIVE="active")
            self.assertEqual((got, calls), (code, []), args)
            self.assertIn(message, err)

    def test_second_update_at_the_same_time(self):
        code, err, calls = self.flash(self.image, ACTIVE="active", FAILS="flock *")
        self.assertEqual((code, calls), (1, []))
        self.assertIn("another mel007_flash.sh is running", err)

    @unittest.skipUnless(shutil.which("flock"), "no flock")
    def test_real_lock(self):
        import fcntl
        started = "systemd: systemctl start mel007-screen.service"
        fake = self.write("bin/systemctl", '#!/bin/sh\necho "systemd: systemctl $*" >>"$CALLS"\n')
        os.chmod(fake, 0o755)
        path = os.path.dirname(fake) + os.pathsep + os.environ["PATH"]
        # the end of the script frees the lock, however it comes
        for signal, last in (("", "python3 /dev/mel007 ping"), ("HUP", self.STOP)):
            code = self.flash(self.image, ACTIVE="active", REAL_FLOCK="1", SIGNAL=signal,
                              PATH=path)[0]
            self.assertEqual(code == 0, not signal)
            end = time.monotonic() + 10
            while started not in self.calls and time.monotonic() < end:
                time.sleep(0.05)
                with open(self.calls_file, encoding="utf-8") as f:
                    self.calls = f.read().splitlines()
            self.assertEqual(self.calls[-2:], [last, started])
        with open(os.path.join(PI, "mel007_flash.sh"), "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            code, err, calls = self.flash(self.image, REAL_FLOCK="1")
        self.assertEqual((code, calls), (1, []))
        self.assertIn("another mel007_flash.sh is running", err)


if __name__ == "__main__":
    unittest.main()
