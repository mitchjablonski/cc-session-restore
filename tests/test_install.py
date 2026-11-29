"""--install, --install --autostart, --uninstall and --gui --only-if-restorable (issue #6).

Every path lives in a temp dir: HOME, APPDATA, XDG_* and CLAUDE_CONFIG_DIR are
fakes. The Windows shortcut writer, the browser and the terminal launcher are
replaced, so nothing touches the real Start menu or Startup folder, and nothing
opens.
"""
import base64
import configparser
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import posixpath
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "cc-session-restore"
FAKE_SID = "11111111-2222-3333-4444-555555555555"


def posix_fixture_path(path):
    """A slash-rooted fixture path, including when the host has a drive letter."""
    text = path.as_posix()
    return text[len(path.drive):] if path.drive else text


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ccsr-install-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        # WSL simulations use slash-rooted paths. On Windows those inherit the
        # current drive, so run from the fixture's drive even when CI checks out
        # on D: and creates temporary files on C:. Restore cwd before cleanup.
        original_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, original_cwd)
        self.home = self.root / "home"
        self.appdata = self.root / "appdata"
        self.config = self.root / "claude-config"
        for d in (self.home, self.appdata, self.config):
            d.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "WSL_DISTRO_NAME")}
        env.update({"HOME": str(self.home), "USERPROFILE": str(self.home),
                    "APPDATA": str(self.appdata), "CLAUDE_CONFIG_DIR": str(self.config),
                    "CC_SESSION_RESTORE_CLAUDE_BIN": "fake-claude-never-execute"})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        loader = importlib.machinery.SourceFileLoader("ccsr_install_under_test", str(SCRIPT))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.m = importlib.util.module_from_spec(spec)
        loader.exec_module(self.m)
        self.m.TEMP_DIRS = set()  # fixtures live in the OS temp folder
        self.shortcuts = []  # (destination, powershell, target, arguments, workdir)
        self.gui_runs = []
        self.real_windows_shortcut = self.m.windows_shortcut
        for name, fake in (
                ("windows_shortcut", lambda *a: self.shortcuts.append((a[4],) + a[:4])),
                ("open_in_browser", self.fail_call("open a browser")),
                ("launch", self.fail_call("launch sessions")),
                ("run_gui", lambda *a, **kw: self.gui_runs.append((a, kw)))):
            p = mock.patch.object(self.m, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def fail_call(self, what):
        def fail(*a, **kw):
            raise AssertionError(f"tests must never {what}")
        return fail

    def platform(self, wsl=False, windows=False, mac=False):
        if wsl:
            # Model WSLENV's translated APPDATA, not the Windows host's spelling.
            os.environ["APPDATA"] = posix_fixture_path(self.appdata)
            # Python 3.13's ntpath.isabs rejects slash-rooted paths. The target
            # is WSL, so give only the loaded module POSIX path semantics.
            target_os = types.SimpleNamespace(**vars(os))
            target_os.path = types.SimpleNamespace(**vars(os.path))
            target_os.path.isabs = lambda path: (posixpath.isabs(path) if self.m.IS_WSL
                                                else os.path.isabs(path))
            p = mock.patch.object(self.m, "os", target_os)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("IS_WSL", wsl), ("IS_WINDOWS", windows), ("IS_MAC", mac)):
            p = mock.patch.object(self.m, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = self.m.main(list(argv))
        return result, out.getvalue()


class WindowsInstallTests(InstallTestCase):
    def programs(self):
        return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"

    def test_wsl_install_autostart_uses_same_launcher_with_flag(self):
        self.platform(wsl=True)
        os.environ["WSL_DISTRO_NAME"] = "FakeDistro"
        self.run_main("--install", "--autostart")
        self.assertEqual(len(self.shortcuts), 2)
        (menu_lnk, *menu), (start_lnk, *start) = self.shortcuts
        self.assertEqual(menu_lnk, self.programs() / "Claude Code sessions.lnk")
        self.assertEqual(start_lnk, self.programs() / "Startup" / "Claude Code sessions.lnk")
        for powershell, target, args, workdir in (menu, start):
            self.assertEqual((powershell, target, workdir), ("powershell.exe", "powershell.exe", "C:\\"))
            self.assertTrue(args.startswith("-NoProfile -WindowStyle Hidden -EncodedCommand "))

        def wsl_args(args):
            cmd = base64.b64decode(args.split()[-1]).decode("utf-16-le")
            prefix = "Start-Process wsl.exe -WindowStyle Hidden -ArgumentList "
            self.assertTrue(cmd.startswith(prefix), cmd)
            literal = cmd[len(prefix):]
            m = re.fullmatch(r"\(\[System\.Text\.Encoding\]::UTF8\.GetString\("
                             r"\[System\.Convert\]::FromBase64String\('([A-Za-z0-9+/=]*)'\)\)\)", literal)
            self.assertIsNotNone(m, literal)
            return base64.b64decode(m.group(1)).decode("utf-8")
        menu_args, start_args = wsl_args(menu[2]), wsl_args(start[2])
        self.assertEqual(menu_args, f'-d FakeDistro --cd "{SCRIPT.parent}" -- "{sys.executable}" '
                                    f'"./{SCRIPT.name}" --gui')
        self.assertEqual(start_args, menu_args + " --only-if-restorable")

    def test_wsl_install_without_autostart_adds_only_start_menu(self):
        self.platform(wsl=True)
        os.environ["WSL_DISTRO_NAME"] = "FakeDistro"
        self.run_main("--install")
        self.assertEqual([s[0] for s in self.shortcuts], [self.programs() / "Claude Code sessions.lnk"])

    def test_wsl_install_refuses_double_quote_path(self):
        self.platform(wsl=True)
        os.environ["WSL_DISTRO_NAME"] = "FakeDistro"
        with mock.patch.object(self.m.sys, "executable", '/opt/py"thon/bin/python3'), \
                self.assertRaises(SystemExit):
            self.run_main("--install", "--autostart")
        self.assertEqual(self.shortcuts, [])

    def test_windows_install_autostart(self):
        self.platform(windows=True)
        pydir = self.root / "Python"
        pydir.mkdir()
        (pydir / "pythonw.exe").touch()
        with mock.patch.object(self.m.sys, "executable", str(pydir / "python.exe")):
            self.run_main("--install", "--autostart")
        self.assertEqual(self.shortcuts, [
            (self.programs() / "Claude Code sessions.lnk", "powershell", pydir / "pythonw.exe",
             subprocess.list2cmdline([str(SCRIPT), "--gui"]), SCRIPT.parent),
            (self.programs() / "Startup" / "Claude Code sessions.lnk", "powershell",
             pydir / "pythonw.exe",
             subprocess.list2cmdline([str(SCRIPT), "--gui", "--only-if-restorable"]), SCRIPT.parent),
        ])

    def test_hostile_startup_path_only_appears_base64_encoded(self):
        # The real shortcut writer, with subprocess.run faked: wslpath -w gives a
        # Windows path with a curly quote and $(), and PowerShell is never run.
        self.platform(wsl=True)
        os.environ["WSL_DISTRO_NAME"] = "FakeDistro"
        hostile = "C:\\Users\\it\u2019s $(calc) `x '"
        wsl_appdata = PurePosixPath("/fake/appdata")
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[0] == "wslpath":
                assert argv[1] == "-w", argv
                rel = PurePosixPath(argv[2]).relative_to(wsl_appdata)
                out = hostile + "\\" + str(rel).replace("/", "\\")
                return subprocess.CompletedProcess(argv, 0, out.encode("utf-8"), b"")
            assert argv[:3] == ["powershell.exe", "-NoProfile", "-Command"], argv
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(self.m, "windows_shortcut", self.real_windows_shortcut), \
                mock.patch.object(self.m, "windows_programs_dir",
                                  return_value=wsl_appdata / "Microsoft/Windows/Start Menu/Programs"), \
                mock.patch.object(self.m.subprocess, "run", fake_run):
            self.run_main("--install", "--autostart")
        scripts = [c[3] for c in calls if c[0] == "powershell.exe"]
        self.assertEqual(len(scripts), 2)
        startup = hostile + "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\Claude Code sessions.lnk"
        literals = re.findall(r"FromBase64String\('([A-Za-z0-9+/=]*)'\)", scripts[1])
        self.assertEqual(base64.b64decode(literals[0]).decode("utf-8"), startup)
        rest = re.sub(r"\(\[System\.Text\.Encoding\]::UTF8\.GetString\("
                      r"\[System\.Convert\]::FromBase64String\('[A-Za-z0-9+/=]*'\)\)\)", "<B64>", scripts[1])
        for bad in ("\u2019", "$(", "`", "calc", "Startup"):
            self.assertNotIn(bad, rest)
        self.assertNotIn("\u2019", scripts[1])
        self.assertNotIn("$(calc)", scripts[1])
        # The launcher inside the shortcut runs --only-if-restorable.
        args = base64.b64decode(literals[1]).decode("utf-8")
        cmd = base64.b64decode(args.split("-EncodedCommand ")[1]).decode("utf-16-le")
        self.assertIn("Start-Process wsl.exe -WindowStyle Hidden -ArgumentList (", cmd)
        self.assertIn(b"--only-if-restorable", base64.b64decode(
            re.search(r"FromBase64String\('([A-Za-z0-9+/=]*)'", cmd).group(1)))

    def test_uninstall_removes_both_shortcuts(self):
        self.platform(windows=True)
        menu = self.programs() / "Claude Code sessions.lnk"
        startup = self.programs() / "Startup" / "Claude Code sessions.lnk"
        other = self.programs() / "Startup" / "Something else.lnk"
        startup.parent.mkdir(parents=True)
        for f in (menu, startup, other):
            f.touch()
        _, out = self.run_main("--uninstall")
        self.assertFalse(menu.exists())
        self.assertFalse(startup.exists())
        self.assertTrue(other.exists())
        self.assertEqual(out.count("Removed "), 2)
        self.assertEqual(self.shortcuts, [])

    def test_uninstall_with_nothing_installed(self):
        self.platform(wsl=True)
        _, out = self.run_main("--uninstall")
        self.assertIn("Nothing to remove", out)

    def test_wsl_appdata_from_wslenv_is_used_as_is(self):
        self.platform(wsl=True)
        with mock.patch.object(self.m.subprocess, "run", self.fail_call("run a subprocess")):
            self.assertEqual(self.m.windows_programs_dir(), self.programs())


class MacInstallTests(InstallTestCase):
    def test_install_autostart_writes_launch_agent(self):
        self.platform(mac=True)
        self.run_main("--install", "--autostart")
        command = self.home / "Applications" / "Claude Code sessions.command"
        self.assertTrue(os.access(command, os.X_OK))
        self.assertTrue(command.read_text().rstrip().endswith(' --gui "$@"'))
        agent = self.home / "Library" / "LaunchAgents" / "com.github.mitchjablonski.cc-session-restore.plist"
        with open(agent, "rb") as f:
            plist = plistlib.load(f)
        self.assertEqual(plist, {
            "Label": "com.github.mitchjablonski.cc-session-restore",
            "RunAtLoad": True,
            "ProgramArguments": [sys.executable, str(SCRIPT), "--gui", "--only-if-restorable"],
        })

    def test_install_without_autostart_and_uninstall(self):
        self.platform(mac=True)
        self.run_main("--install")
        command = self.home / "Applications" / "Claude Code sessions.command"
        self.assertTrue(command.exists())
        self.assertFalse((self.home / "Library").exists())
        self.run_main("--install", "--autostart")
        _, out = self.run_main("--uninstall")
        self.assertFalse(command.exists())
        self.assertEqual(list((self.home / "Library" / "LaunchAgents").iterdir()), [])
        self.assertEqual(out.count("Removed "), 2)


    def test_command_pins_iterm_only_when_installed_from_it(self):
        self.platform(mac=True)
        command = self.home / "Applications" / "Claude Code sessions.command"
        for env, pinned in (({"TERM_PROGRAM": "Apple_Terminal"}, False),
                            ({"TERM_PROGRAM": "iTerm.app"}, True),
                            ({"TERM_PROGRAM": "iTerm.app", "CC_SESSION_RESTORE_TERMINAL": "tmux"}, False)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                os.environ.pop("TMUX", None)
                if "CC_SESSION_RESTORE_TERMINAL" not in env:
                    os.environ.pop("CC_SESSION_RESTORE_TERMINAL", None)
                self.run_main("--install")
                text = command.read_text()
                self.assertEqual("CC_SESSION_RESTORE_TERMINAL" in text, pinned, text)


class LinuxInstallTests(InstallTestCase):
    def read_desktop(self, path):
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read(path, encoding="utf-8")
        return parser["Desktop Entry"]

    def test_install_autostart_writes_desktop_files(self):
        self.platform()
        self.run_main("--install", "--autostart")
        # Desktop Entry string parsing unescapes backslashes once before Exec
        # parsing does so again. Host Windows paths therefore need four slashes.
        quoted = '"{}" "{}"'.format(str(sys.executable).replace("\\", "\\" * 4),
                                     str(SCRIPT).replace("\\", "\\" * 4))
        menu = self.read_desktop(self.home / ".local/share/applications/cc-session-restore.desktop")
        self.assertEqual(menu["Exec"], quoted + " --gui")
        self.assertEqual(menu["Categories"], "Development;")
        auto = self.read_desktop(self.home / ".config/autostart/cc-session-restore.desktop")
        self.assertEqual(auto["Type"], "Application")
        self.assertEqual(auto["Name"], "Claude Code sessions")
        self.assertEqual(auto["Exec"], quoted + " --gui --only-if-restorable")
        self.assertEqual(auto["Terminal"], "false")
        self.assertEqual(auto["X-GNOME-Autostart-enabled"], "true")

    def test_xdg_dirs_and_uninstall(self):
        self.platform()
        os.environ["XDG_CONFIG_HOME"] = str(self.root / "cfg")
        os.environ["XDG_DATA_HOME"] = str(self.root / "data")
        self.run_main("--install", "--autostart")
        menu = self.root / "data/applications/cc-session-restore.desktop"
        auto = self.root / "cfg/autostart/cc-session-restore.desktop"
        self.assertTrue(menu.exists() and auto.exists())
        self.run_main("--uninstall")
        self.assertFalse(menu.exists() or auto.exists())

    def test_install_without_autostart(self):
        self.platform()
        self.run_main("--install")
        self.assertFalse((self.home / ".config/autostart").exists())

    def test_autostart_needs_install(self):
        self.platform()
        with self.assertRaises(SystemExit):
            self.run_main("--autostart")
        self.assertFalse((self.home / ".config").exists())


class DryRunTests(InstallTestCase):
    def tree(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))

    def check_install_dry_run(self, flag_text):
        before = self.tree()
        _, out = self.run_main("--install", "--autostart", "--dry-run")
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.shortcuts, [])
        self.assertEqual(out.count("Would add "), 2)
        self.assertNotIn("Added", out)
        self.assertIn(flag_text, out)
        return out

    def test_linux_install_dry_run_writes_nothing(self):
        self.platform()
        out = self.check_install_dry_run("--gui --only-if-restorable")
        self.assertIn(str(self.home / ".config/autostart/cc-session-restore.desktop"), out)

    def test_mac_install_dry_run_writes_nothing(self):
        self.platform(mac=True)
        out = self.check_install_dry_run("<string>--only-if-restorable</string>")
        self.assertIn("RunAtLoad", out)

    def test_windows_install_dry_run_writes_nothing(self):
        self.platform(windows=True)
        self.check_install_dry_run("--gui --only-if-restorable")

    def test_wsl_install_dry_run_writes_nothing(self):
        self.platform(wsl=True)
        os.environ["WSL_DISTRO_NAME"] = "FakeDistro"
        out = self.check_install_dry_run("-EncodedCommand")
        self.assertIn("Startup", out)

    def test_install_dry_run_without_autostart(self):
        self.platform()
        _, out = self.run_main("--install", "--dry-run")
        self.assertEqual(out.count("Would add "), 1)
        self.assertEqual(self.tree(), sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")))
        self.assertFalse((self.home / ".local").exists())

    def test_uninstall_dry_run_removes_nothing(self):
        for kw in ({}, {"mac": True}, {"windows": True}):
            with self.subTest(**kw):
                for name in ("IS_WSL", "IS_WINDOWS", "IS_MAC"):
                    setattr(self.m, name, False)
                self.platform(**kw)
                paths = self.m.install_paths()
                for p in paths:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.touch()
                _, out = self.run_main("--uninstall", "--dry-run")
                self.assertTrue(all(p.exists() for p in paths))
                self.assertEqual(out.count("Would remove "), 2)
                self.assertNotIn("Removed", out)


class WslAppdataTests(InstallTestCase):
    """Model WSL cmd.exe/wslpath without executing host-specific programs."""

    def setUp(self):
        super().setUp()
        self.platform(wsl=True)
        self.out_file, self.log = self.root / "cmd-out", self.root / "cmd-log"
        self.drives = self.root / "drives"
        del os.environ["APPDATA"]
        p = mock.patch.object(self.m.subprocess, "run", self.fake_run)
        p.start()
        self.addCleanup(p.stop)

    def fake_run(self, argv, **kwargs):
        if argv[0] == "cmd.exe":
            self.assertEqual(argv, ["cmd.exe", "/d", "/c", "echo %APPDATA%"])
            with self.log.open("a", encoding="utf-8") as f:
                f.write(json.dumps([argv[1:], kwargs.get("cwd")]) + "\n")
            return subprocess.CompletedProcess(argv, 0, self.out_file.read_bytes(), b"")
        self.assertEqual(argv[:2], ["wslpath", "-u"])
        win = PureWindowsPath(argv[2])
        translated = self.drives / win.drive[0].lower()
        translated = translated.joinpath(*win.parts[1:])
        return subprocess.CompletedProcess(argv, 0,
            (posix_fixture_path(translated) + "\n").encode("utf-8"), b"")

    def cmd_says(self, data):
        self.out_file.write_bytes(data)

    def roaming(self, user="fake"):
        d = self.drives / "c" / "Users" / user / "AppData" / "Roaming"
        d.mkdir(parents=True)
        return d

    def programs(self):
        try:
            # Slash-rooted Windows-host fixture paths refer to the current
            # drive; normalize only for comparison with our absolute fixture.
            return self.m.windows_programs_dir().resolve()
        except SystemExit as e:
            self.die_message = str(e.code)
            raise

    def cmd_calls(self):
        return [json.loads(l)[0] for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_plain_output(self):
        roaming = self.roaming()
        self.cmd_says(b"C:\\Users\\fake\\AppData\\Roaming\r\n")
        self.assertEqual(self.programs(), roaming / "Microsoft/Windows/Start Menu/Programs")
        self.assertEqual(self.cmd_calls(), [["/d", "/c", "echo %APPDATA%"]])

    def test_banner_before_the_path(self):
        roaming = self.roaming()
        self.cmd_says(b"Microsoft Windows [Version 10.0.0]\r\n(c) Fake banner\r\n\r\n"
                      b"C:\\Users\\fake\\AppData\\Roaming\r\n\r\n")
        self.assertEqual(self.programs(), roaming / "Microsoft/Windows/Start Menu/Programs")

    def test_garbage(self):
        self.cmd_says(b"\x00\xff garbage %APPDATA%\r\n")
        with self.assertRaises(SystemExit):
            self.programs()
        self.assertIn("not a Windows path", self.die_message)

    def test_unset_variable_is_echoed_back(self):
        self.cmd_says(b"%APPDATA%\r\n")
        with self.assertRaises(SystemExit):
            self.programs()

    def test_relative_path(self):
        self.cmd_says(b"Users\\fake\\AppData\\Roaming\r\n")
        with self.assertRaises(SystemExit):
            self.programs()

    def test_non_ascii_utf8(self):
        roaming = self.roaming("J\u00f6rg")
        self.cmd_says("C:\\Users\\J\u00f6rg\\AppData\\Roaming\r\n".encode("utf-8"))
        self.assertEqual(self.programs(), roaming / "Microsoft/Windows/Start Menu/Programs")

    def test_non_ascii_oem_code_page_does_not_crash(self):
        self.roaming("J\u00f6rg")
        self.cmd_says("C:\\Users\\J\u00f6rg\\AppData\\Roaming\r\n".encode("cp850"))
        with self.assertRaises(SystemExit):  # a clear die(), not a UnicodeDecodeError
            self.programs()
        self.assertIn("Set APPDATA", self.die_message)

    def test_wslpath_result_must_exist(self):
        self.cmd_says(b"C:\\Users\\nobody\\AppData\\Roaming\r\n")
        with self.assertRaises(SystemExit):
            self.programs()
        self.assertIn("isn't a folder", self.die_message)

    def test_windows_form_appdata_skips_cmd(self):
        roaming = self.roaming()
        os.environ["APPDATA"] = "C:\\Users\\fake\\AppData\\Roaming"
        self.assertEqual(self.programs(), roaming / "Microsoft/Windows/Start Menu/Programs")
        self.assertEqual(self.cmd_calls(), [])

    def test_relative_appdata_is_ignored(self):
        roaming = self.roaming()
        os.environ["APPDATA"] = "relative/appdata"
        self.cmd_says(b"C:\\Users\\fake\\AppData\\Roaming\r\n")
        self.assertEqual(self.programs(), roaming / "Microsoft/Windows/Start Menu/Programs")
        self.assertEqual(len(self.cmd_calls()), 1)

    def test_native_windows_needs_absolute_appdata(self):
        self.m.IS_WSL, self.m.IS_WINDOWS = False, True
        os.environ["APPDATA"] = "relative/appdata"
        with self.assertRaises(SystemExit):
            self.programs()
        self.assertEqual(self.cmd_calls(), [])


class OnlyIfRestorableTests(InstallTestCase):
    def session(self, was_open):
        project = self.root / "project"
        project.mkdir()
        folder = self.config / "projects" / "fake-project"
        folder.mkdir(parents=True)
        (folder / (FAKE_SID + ".jsonl")).write_text(json.dumps(
            {"type": "user", "cwd": str(project), "entrypoint": "cli", "sessionId": FAKE_SID}) + "\n")
        if was_open:  # a leftover registry file for a process that no longer exists
            (self.config / "sessions").mkdir()
            now_ms = int(time.time() * 1000)
            (self.config / "sessions" / "999999.json").write_text(json.dumps(
                {"pid": 999999, "sessionId": FAKE_SID, "cwd": str(project), "startedAt": now_ms,
                 "updatedAt": now_ms, "kind": "interactive", "entrypoint": "cli"}))

    def gui(self):
        with mock.patch.object(self.m, "is_alive", lambda d: False):
            return self.run_main("--gui", "--only-if-restorable", "--no-browser")

    def test_no_sessions_exits_silently(self):
        result, out = self.gui()
        self.assertEqual((result, out, self.gui_runs, self.m.FAILED), (False, "", [], []))

    def test_nothing_prechecked_exits_silently(self):
        self.session(was_open=False)
        result, out = self.gui()
        self.assertEqual((result, out, self.gui_runs, self.m.FAILED), (False, "", [], []))

    def test_prechecked_session_opens_picker(self):
        self.session(was_open=True)
        self.gui()
        self.assertEqual(len(self.gui_runs), 1)
        self.assertEqual(self.gui_runs[0][1]["browser"], False)

    def test_plain_gui_still_opens_without_prechecked(self):
        self.session(was_open=False)
        self.run_main("--gui", "--no-browser")
        self.assertEqual(len(self.gui_runs), 1)

    def test_only_if_restorable_implies_gui(self):
        self.session(was_open=True)
        with mock.patch.object(self.m, "is_alive", lambda d: False):
            self.run_main("--only-if-restorable", "--no-browser")
        self.assertEqual(len(self.gui_runs), 1)

    def test_only_if_restorable_alone_exits_silently(self):
        self.session(was_open=False)
        result, out = self.run_main("--only-if-restorable")
        self.assertEqual((result, out, self.gui_runs), (False, "", []))

    def test_exit_code_is_zero(self):
        # Real process, empty config: exits before serving. --no-browser in case it didn't.
        proc = subprocess.run([sys.executable, str(SCRIPT), "--gui", "--only-if-restorable",
                               "--no-browser"], capture_output=True, text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
