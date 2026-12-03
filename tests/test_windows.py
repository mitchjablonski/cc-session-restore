"""Native Windows integration checks; never open a window or read real sessions."""
import base64
import re
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


# Every character PowerShell reads as a single quote, plus $(), a backtick and ;.
HOSTILE = "' \u2018 \u2019 \u201a \u201b $(calc) `x ;"
# The same without U+201B, which isn't in the ANSI code page WScript.Shell needs.
HOSTILE_ANSI = "' \u2018 \u2019 \u201a $(calc) `x ;"
EXPR = re.compile(r"\(\[System\.Text\.Encoding\]::UTF8\.GetString\("
                  r"\[System\.Convert\]::FromBase64String\('([A-Za-z0-9+/=]*)'\)\)\)")
PLAIN = re.compile(r"'([A-Za-z0-9._=+/-]*)'")


def ps_values(source):
    """The string values in generated PowerShell, and the source with them cut out."""
    values = [base64.b64decode(m).decode("utf-8") for m in EXPR.findall(source)]
    return values, EXPR.sub("<EXPR>", source)


def ps_args(line):
    """Decode a printed '& a b c' line made only of ps_literal() values."""
    tokens = re.findall(EXPR.pattern + "|" + PLAIN.pattern, line)
    rebuilt = " ".join(("'" + p + "'") if not b else restore.ps_literal(base64.b64decode(b).decode("utf-8"))
                            for b, p in tokens)
    assert rebuilt == line.strip(), (rebuilt, line)  # nothing else in the line
    args = [base64.b64decode(b).decode("utf-8") if b else p for b, p in tokens]
    return args


def assert_no_raw(test, source, values):
    """No quote-like, $() or backtick outside base64, and no raw untrusted value."""
    _, rest = ps_values(source)
    rest = PLAIN.sub("<LIT>", rest)
    for bad in ("'", "\u2018", "\u2019", "\u201a", "\u201b", "$(", "`"):
        test.assertNotIn(bad, rest, source)
    for v in values:
        test.assertNotIn(v, source)


SCRIPT = Path(__file__).resolve().parents[1] / "cc-session-restore"
loader = importlib.machinery.SourceFileLoader("restore_windows_tests", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
restore = importlib.util.module_from_spec(spec)
loader.exec_module(restore)


@unittest.skipUnless(os.name == "nt", "native Windows integration")
class WindowsTests(unittest.TestCase):
    # Arguments that trip up cmd, Windows PowerShell 5.1 or argv parsing.
    TRICKY = ["--name=two words", "", "a&b^|<>!()", "%CCSR_TEST_EXPAND%", "!CCSR_TEST_EXPAND!", "%%", "100%",
              "C:\\a b\\", "C:\\end\\\\", "x\\", "caf\u00e9 \u65e5\u672c " + HOSTILE]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ccsr-windows-")
        self.addCleanup(self.temp.cleanup)
        # The session folder: everything cmd, PowerShell or wt might expand.
        self.folder = Path(self.temp.name) / ("space & caret^ %CCSR_TEST_EXPAND% ! (x) \u00e9 \u65e5\u672c "
                                              + HOSTILE)
        self.folder.mkdir()
        # Fake commands live apart: a .cmd path can't hold % (cmd expands it),
        # and a PATH entry can't hold ;.
        self.bin = Path(self.temp.name) / ("bin & caret^ ! (x) \u00e9 \u65e5\u672c " + HOSTILE.replace(" ;", ""))
        self.bin.mkdir()
        self.capture = self.bin / "capture.py"
        self.capture.write_text(
            "import json, os, sys\n"
            "print('CAPTURE:' + json.dumps({'args': sys.argv[1:], 'cwd': os.getcwd()}))\n",
            encoding="utf-8")
        # As in npm's shim: forward arguments to a native executable with %*.
        self.shim = self.bin / "fake claude.cmd"
        self.shim.write_text('@"' + sys.executable + '" "%~dp0capture.py" %*\r\n')
        self.session = {"cwd": str(self.folder), "title": "fake; title & ! " + HOSTILE,
                        "id": "session & ^ %CCSR_TEST_EXPAND% ! (x) space \u00e9 \u65e5\u672c " + HOSTILE}
        self.env = mock.patch.dict(os.environ, {"CCSR_TEST_EXPAND": "SHOULD_NOT_EXPAND"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def shells(self):
        """Windows PowerShell 5.1, and PowerShell 7 where installed (as on CI)."""
        return ["powershell.exe"] + (["pwsh.exe"] if shutil.which("pwsh.exe") else [])

    def command(self, shell, terminal, claude, extra="", session=None):
        with mock.patch.object(restore, "windows_powershell", return_value=shell), \
                mock.patch.object(restore, "CLAUDE_BIN", str(claude)), \
                mock.patch.object(restore, "CLAUDE_ARGS", extra):
            argv, kw = restore.launch_cmd(session or self.session, terminal)
        if terminal == "windows-terminal":
            # Run only what wt would start in the tab, hidden and from elsewhere.
            self.assertEqual(argv[:3], ["wt.exe", "-w", restore.WINDOW_NAME])
            argv = argv[argv.index("new-tab") + 3:]
            self.assertEqual(argv[0], shell)
            return argv, {"cwd": os.path.expanduser("~")}
        self.assertEqual(kw, {"cwd": (session or self.session)["cwd"],
                              "creationflags": subprocess.CREATE_NEW_CONSOLE, "console": True})
        return argv, {"cwd": kw["cwd"]}

    def run_hidden(self, argv, **kw):
        # PowerShell runs with -NoExit; the "exit" on stdin closes it.
        kw.setdefault("errors", "replace")
        return subprocess.run(argv, input="exit\r\n", text=True, capture_output=True,
                              timeout=60, creationflags=subprocess.CREATE_NO_WINDOW, **kw)

    def captured(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        lines = [line for line in result.stdout.splitlines() if line.startswith("CAPTURE:")]
        self.assertTrue(lines, result.stderr + result.stdout)
        line = lines[0]
        return json.loads(line[len("CAPTURE:"):])

    def assert_folder(self, cwd, folder=None):
        folder = str(folder or self.folder)
        self.assertTrue(os.path.normcase(cwd) == os.path.normcase(folder) or os.path.samefile(cwd, folder),
                        (cwd, folder))

    def fake_exe(self):
        """A real .exe that prints its argv: pip's console-script launcher with
        capture.py appended, the way pip builds Scripts\\pip.exe."""
        try:
            import pip._vendor.distlib as distlib
        except ImportError:
            self.skipTest("pip's script launcher is not installed")
        launcher = Path(distlib.__file__).parent / ("t64.exe" if sys.maxsize > 2 ** 32 else "t32.exe")
        if not launcher.exists():
            self.skipTest("pip's script launcher is not installed")
        import io
        import zipfile
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("__main__.py", self.capture.read_text(encoding="utf-8"))
        exe = self.bin / "fake claude native.exe"
        exe.write_bytes(launcher.read_bytes() + b'#!"' + sys.executable.encode("utf-8") + b'"\n'
                        + archive.getvalue())
        return exe

    def test_windows_argument_splitting(self):
        self.assertEqual(restore.windows_args('--model opus --name="two words" "" "C:\\a b"'),
                         ["--model", "opus", "--name=two words", "", "C:\\a b"])

    def check_tricky(self, claude):
        extra = subprocess.list2cmdline(self.TRICKY)
        self.assertEqual(restore.windows_args(extra), self.TRICKY)
        for shell in self.shells():
            for terminal in ("windows-console", "windows-terminal"):
                with self.subTest(shell=shell, terminal=terminal):
                    argv, kw = self.command(shell, terminal, claude, extra)
                    result = self.captured(self.run_hidden(argv, **kw))
                    self.assertEqual(result["args"], ["--resume", self.session["id"], *self.TRICKY])
                    self.assert_folder(result["cwd"])

    def test_cmd_shim_gets_tricky_arguments_in_original_folder(self):
        self.check_tricky(self.shim)

    def test_native_exe_gets_tricky_arguments_in_original_folder(self):
        self.check_tricky(self.fake_exe())

    def set_command_processor(self, **values):
        """Set cmd's per-user AutoRun/DelayedExpansion for this test only."""
        import winreg
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Software\\Microsoft\\Command Processor")
        self.addCleanup(winreg.CloseKey, key)
        for name, (kind, value) in values.items():
            try:
                old = winreg.QueryValueEx(key, name)
                self.addCleanup(winreg.SetValueEx, key, name, 0, old[1], old[0])
            except FileNotFoundError:
                self.addCleanup(winreg.DeleteValue, key, name)
            winreg.SetValueEx(key, name, 0, kind, value)

    def test_cmd_shim_ignores_autorun_and_delayed_expansion(self):
        import winreg
        self.set_command_processor(AutoRun=(winreg.REG_EXPAND_SZ, "cd /d %TEMP%"),
                                   DelayedExpansion=(winreg.REG_DWORD, 1))
        # The settings are live: a plain cmd moves to %TEMP% and expands !VAR!.
        plain = self.run_hidden([os.environ["ComSpec"], "/c", "cd & echo !CCSR_TEST_EXPAND!"], cwd=str(self.folder))
        self.assertIn("SHOULD_NOT_EXPAND", plain.stdout)
        self.assertIn(os.path.normcase(os.environ["TEMP"]), os.path.normcase(plain.stdout))
        self.check_tricky(self.shim)

    def test_missing_folder_stops_before_claude(self):
        session = dict(self.session, cwd=str(self.folder / "gone"))
        for shell in self.shells():
            with self.subTest(shell=shell):
                argv, kw = self.command(shell, "windows-terminal", self.shim, session=session)
                result = self.run_hidden(argv, **kw)
                self.assertNotIn("CAPTURE:", result.stdout, result.stdout + result.stderr)
                self.assertIn("gone", result.stderr + result.stdout)

    def test_rejects_literal_quotes_without_launching(self):
        for claude in (self.shim, self.bin / "claude.exe"):
            lines = []
            with self.subTest(claude=claude), mock.patch.object(restore, "CLAUDE_BIN", str(claude)), \
                    mock.patch.object(restore, "CLAUDE_ARGS", '--value \\\"quoted\\\"'), \
                    mock.patch.object(restore.subprocess, "Popen") as popen:
                errors = restore.launch([self.session], terminal="windows-console", log=lines.append)
            self.assertIn("double quotes", errors[0])
            popen.assert_not_called()

    def test_console_launch_keeps_keyboard_and_screen_handles(self):
        with mock.patch.object(restore, "CLAUDE_BIN", str(self.shim)), \
                mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                mock.patch.object(restore.subprocess, "Popen") as popen, \
                mock.patch.object(restore.time, "sleep"), mock.patch("builtins.print"):
            self.assertEqual(restore.launch([self.session], terminal="windows-console"), [])
        kw = popen.call_args[1]
        self.assertEqual(kw, {"cwd": str(self.folder), "creationflags": subprocess.CREATE_NEW_CONSOLE})

    def test_detection_prefers_windows_terminal_then_console(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(restore, "IS_WSL", False), \
                mock.patch.object(restore.shutil, "which", return_value="wt.exe"):
            self.assertEqual(restore.detect_terminal(), "windows-terminal")
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(restore, "IS_WSL", False), \
                mock.patch.object(restore.shutil, "which", return_value=None):
            self.assertEqual(restore.detect_terminal(), "windows-console")

    def test_path_resolves_npm_style_cmd_shim(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}):
            for shell in self.shells():
                with self.subTest(shell=shell):
                    argv, kw = self.command(shell, "windows-console", "fake claude")
                    result = self.captured(self.run_hidden(argv, **kw))
                    self.assertEqual(result["args"], ["--resume", self.session["id"]])

    def test_explicit_powershell_shim(self):
        shim = self.bin / "fake claude.ps1"
        q = restore.ps_literal
        # A BOM makes Windows PowerShell read the non-ASCII path as UTF-8.
        shim.write_text("& " + q(sys.executable) + " " + q(self.capture) + " @args\n",
                        encoding="utf-8-sig")
        for shell in self.shells():
            with self.subTest(shell=shell):
                policy = self.run_hidden([shell, "-NoProfile", "-Command", "Get-ExecutionPolicy"])
                if any(p in policy.stdout for p in ("Restricted", "AllSigned")):
                    self.skipTest("local policy blocks unsigned .ps1 files; policy is preserved")
                argv, kw = self.command(shell, "windows-terminal", shim, '"a&b^%!()"')
                raw = self.run_hidden(argv, **kw)
                if "running scripts is disabled" in raw.stderr or "is not digitally signed" in raw.stderr:
                    self.skipTest("local policy blocks unsigned .ps1 files; policy is preserved")
                result = self.captured(raw)
                self.assertEqual(result["args"], ["--resume", self.session["id"], "a&b^%!()"])
                self.assert_folder(result["cwd"])

    def test_unc_folder(self):
        drive, rest = os.path.splitdrive(str(self.folder))
        unc = "\\\\localhost\\" + drive[0] + "$" + rest
        if not os.path.isdir(unc):
            self.skipTest("no administrative share to reach the temp folder by UNC path")
        session = dict(self.session, cwd=unc)
        exe = self.fake_exe()
        for shell in self.shells():
            for terminal in ("windows-console", "windows-terminal"):
                with self.subTest(shell=shell, terminal=terminal):
                    argv, kw = self.command(shell, terminal, exe, session=session)
                    result = self.captured(self.run_hidden(argv, **kw))
                    self.assertEqual(result["args"], ["--resume", self.session["id"]])
                    self.assert_folder(result["cwd"], unc)
        with mock.patch.object(restore, "CLAUDE_BIN", str(self.shim)), \
                self.assertRaisesRegex(ValueError, "UNC"):
            restore.launch_cmd(session, "windows-console")

    def test_dry_run_is_runnable_powershell(self):
        for shell in self.shells():
            lines = []
            with mock.patch.object(restore, "windows_powershell", return_value=shell), \
                    mock.patch.object(restore, "CLAUDE_BIN", str(self.shim)), \
                    mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                    mock.patch.object(restore.subprocess, "Popen") as popen:
                restore.launch([self.session], dry_run=True, terminal="windows-console", log=lines.append)
                popen.assert_not_called()
            with self.subTest(shell=shell):
                # Pasted into Windows PowerShell, the most restrictive of the two.
                result = self.captured(self.run_hidden(["powershell.exe", "-NoProfile", "-Command", lines[0]]))
                self.assertEqual(result["args"], ["--resume", self.session["id"]])
                self.assert_folder(result["cwd"])

    def test_windows_terminal_keeps_data_out_of_command_syntax(self):
        with mock.patch.object(restore, "CLAUDE_BIN", str(self.shim)), \
                mock.patch.object(restore, "CLAUDE_ARGS", ""):
            argv, kw = restore.launch_cmd(self.session, "windows-terminal")
        self.assertEqual(argv[0], "wt.exe")
        self.assertIn(restore.wt(["fake; title & ! " + HOSTILE])[0], argv)
        self.assertNotIn("-d", argv)  # wt would expand %CCSR_TEST_EXPAND% in -d
        self.assertEqual(kw, {})
        self.assertEqual(argv[-5:-1], ["-NoLogo", "-NoProfile", "-NoExit", "-EncodedCommand"])
        script = base64.b64decode(argv[-1]).decode("utf-16-le")
        self.assertTrue(script.startswith("Set-Location -LiteralPath " + restore.ps_literal(self.folder)
                                          + " -ErrorAction Stop; "))
        assert_no_raw(self, script, [str(self.folder), self.session["id"]])
        self.assertIn("$PSNativeCommandArgumentPassing = 'Legacy'", script)
        self.assertIn("& $env:ComSpec ", script)
        values = ps_values(script)[0]
        self.assertEqual(values[1:4], ["/v:off", '"', '"' + str(self.shim) + '"'])
        self.assertIn(restore.native_arg(self.session["id"], batch=True), ps_values(script)[0])

    def test_pid_reuse_is_dead(self):
        now_ms = time.time() * 1000
        self.assertTrue(restore._alive_windows(os.getpid(), now_ms))
        self.assertFalse(restore._alive_windows(os.getpid(), now_ms - 3600 * 1000))

    def test_live_dead_and_invalid_pids_and_boot_time(self):
        self.assertTrue(restore._alive_windows(os.getpid()))
        for pid in (0, -1, True, None, 2 ** 32 + os.getpid()):
            self.assertFalse(restore._alive_windows(pid))
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            self.assertTrue(restore._alive_windows(proc.pid))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        self.assertFalse(restore._alive_windows(proc.pid))
        boot = restore.boot_time()
        self.assertIsInstance(boot, float)
        self.assertLess(boot, time.time())
        self.assertGreater(boot, 0)

    def test_real_shortcut_readback_in_temporary_folder(self):
        # WScript.Shell can't save shortcuts outside the ANSI code page, so this
        # folder keeps the shell metacharacters but not the non-ASCII part.
        folder = Path(self.temp.name) / ("space & caret^ %CCSR_TEST_EXPAND% ! (x) " + HOSTILE_ANSI)
        folder.mkdir()
        shortcut = folder / "test sessions.lnk"
        arguments = subprocess.list2cmdline([str(SCRIPT), "--gui"])
        restore.windows_shortcut("powershell.exe", sys.executable, arguments, folder, shortcut)
        q = restore.ps_literal(shortcut)
        result = self.run_hidden(["powershell.exe", "-NoProfile", "-Command",
                                  "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
                                  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut(" + q + ");"
                                  "$s | Select-Object TargetPath,Arguments,WorkingDirectory,WindowStyle | ConvertTo-Json"],
                                 encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["TargetPath"].lower(), sys.executable.lower())
        self.assertEqual(data["Arguments"], arguments)
        self.assertEqual(data["WorkingDirectory"], str(folder))
        self.assertEqual(data["WindowStyle"], 7)

    def test_install_rejects_non_ansi_paths_before_powershell(self):
        with mock.patch.object(restore.subprocess, "run") as run, \
                self.assertRaises(SystemExit) as cm:
            restore.windows_shortcut("powershell.exe", sys.executable, "--gui", self.folder,
                                     self.folder / "x.lnk")
        run.assert_not_called()
        self.assertIn("code page", str(cm.exception))

    def test_install_selects_pythonw_with_console_fallback(self):
        for exists in (True, False):
            with self.subTest(pythonw=exists), mock.patch.object(restore, "IS_WSL", False), \
                    mock.patch.object(restore.Path, "exists", return_value=exists), \
                    mock.patch.object(restore, "windows_shortcut") as shortcut, \
                    mock.patch("builtins.print"):
                restore.install()
            args = shortcut.call_args[0]
            expected = Path(sys.executable).with_name("pythonw.exe") if exists else sys.executable
            self.assertEqual(str(args[1]), str(expected))
            self.assertEqual(args[2], subprocess.list2cmdline([str(SCRIPT), "--gui"]))


def ps51_join(args):
    """Windows PowerShell 5.1's native command line: quote only on whitespace
    outside quotes, never escape, and drop empty arguments."""
    out = []
    for a in args:
        if not a:
            continue
        quoted, needs = False, False
        for c in a:
            if c == '"':
                quoted = not quoted
            elif c.isspace() and not quoted:
                needs = True
        out.append('"' + a + '"' if needs else a)
    return " ".join(out)


def argv_w(line):
    """CommandLineToArgvW's rules for the arguments after argv[0]."""
    args, cur, have, quoted, i = [], "", False, False, 0
    while i < len(line):
        c = line[i]
        if c == "\\":
            n = len(line[i:]) - len(line[i:].lstrip("\\"))
            if line[i + n:i + n + 1] == '"':
                cur += "\\" * (n // 2)
                if n % 2:
                    cur += '"'
                    i += n + 1
                else:
                    i += n
                have = True
                continue
            cur, have, i = cur + "\\" * n, True, i + n
            continue
        if c == '"':
            if quoted and line[i + 1:i + 2] == '"':
                cur, i = cur + '"', i + 2
                continue
            quoted, have, i = not quoted, True, i + 1
            continue
        if c.isspace() and not quoted:
            if have:
                args.append(cur)
            cur, have, i = "", False, i + 1
            continue
        cur, have, i = cur + c, True, i + 1
    if have:
        args.append(cur)
    return args


class PortableStringTests(unittest.TestCase):
    """Pure string building and mocked ctypes; safe to run on any OS."""

    def dry_run_argv(self, title):
        session = {"cwd": "C:\\Users\\me\\proj", "title": title, "id": "abc"}
        lines = []
        with mock.patch.object(restore, "IS_WINDOWS", True), \
                mock.patch.object(restore, "CLAUDE_BIN", "claude"), \
                mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                mock.patch.object(restore.shutil, "which", return_value=None), \
                mock.patch.object(restore.subprocess, "Popen") as popen:
            errors = restore.launch([session], dry_run=True, terminal="windows-terminal",
                                    log=lines.append)
            popen.assert_not_called()
            argv, _ = restore.launch_cmd(session, "windows-terminal")
        self.assertEqual(errors, [])
        line = lines[0]
        self.assertTrue(line.startswith("& 'wt.exe' "))
        self.assertEqual(ps_args(line[2:]), argv)  # what PowerShell hands wt
        assert_no_raw(self, line, [session["title"]] if len(session["title"]) > 1 else [])
        return argv

    def test_emulators_reproduce_the_reported_split(self):
        self.assertEqual(argv_w(ps51_join(["--title", 'a b" calc.exe "c'])),
                         ["--title", "a b", "calc.exe", "c"])

    def test_dry_run_titles_survive_powershell_5_and_7(self):
        for title, expect in [('a b" calc.exe "c', "a b' calc.exe 'c"),
                              ('Fix "login" bug', "Fix 'login' bug"),
                              ("-x --help", "x --help"), ("trailing \\ \\", "trailing"),
                              ('"', "'"), (" - ", "claude"), ("caf\u00e9 \u65e5\u672c; a", "caf\u00e9 \u65e5\u672c\\; a")]:
            with self.subTest(title=title):
                argv = self.dry_run_argv(title)
                self.assertEqual(argv[argv.index("--title") + 1], expect)
                self.assertEqual(argv_w(ps51_join(argv[1:])), argv[1:])  # Windows PowerShell 5.1
                self.assertEqual(argv_w(subprocess.list2cmdline(argv[1:])), argv[1:])  # PS 7.3+, Popen
                self.assertTrue(all(restore.ps_native_safe(a) for a in argv))

    def test_ps_str_round_trips_any_text(self):
        for value in ("", "plain-1.0", HOSTILE, "C:\\a b\\", "\u00e9 \u65e5\u672c", '"$env:X"'):
            expr = restore.ps_literal(value)
            self.assertEqual(ps_args(expr), [value])
            if value not in ("", "plain-1.0"):
                assert_no_raw(self, expr, [value])

    def hostile_session(self):
        return {"cwd": "C:\\x" + HOSTILE + "\\proj", "title": "t " + HOSTILE, "id": "id" + HOSTILE}

    def test_bootstrap_has_no_raw_untrusted_text(self):
        s = self.hostile_session()
        for claude, arg in (("claude", '"' + s["id"] + '"'), ("C:\\npm\\claude.cmd", '"' + s["id"] + '"'),
                            ("C:\\npm\\claude.ps1", s["id"])):
            with self.subTest(claude=claude), mock.patch.object(restore, "CLAUDE_BIN", claude), \
                    mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                    mock.patch.object(restore.shutil, "which", return_value=None):
                argv, _ = restore.launch_cmd(s, "windows-terminal")
            self.assertEqual(argv[-6:-1], ["powershell.exe", "-NoLogo", "-NoProfile", "-NoExit",
                                           "-EncodedCommand"])
            script = base64.b64decode(argv[-1]).decode("utf-16-le")
            assert_no_raw(self, script, [s["cwd"], s["id"]])
            values, _ = ps_values(script)
            self.assertIn(s["cwd"], values)
            self.assertIn(arg, values)
            self.assertEqual("Legacy" in script, not claude.endswith(".ps1"))

    def test_native_arg_survives_legacy_argument_passing(self):
        # What Windows PowerShell 5.1 (and 7 in Legacy mode) puts on the command
        # line, read back by the native argv parser.
        for value in ("", "plain", "a b", "C:\\a b\\", "C:\\end\\\\", "x\\", "\\\\server\\share",
                      "--name=two words", "a&b^|<>!()", "%PATH%", "\t", "caf\u00e9 \u65e5\u672c " + HOSTILE):
            for batch in (False, True):
                with self.subTest(value=value, batch=batch):
                    arg = restore.native_arg(value, batch)
                    if not batch or "%" not in value:
                        self.assertEqual(argv_w(ps51_join([arg, "next"])), [value, "next"])
                    if re.search(r"[^A-Za-z0-9#$*+./:?@_\\-]", value) or not value:
                        self.assertTrue(arg.startswith('"') and arg.endswith('"'), arg)

    def test_native_arg_keeps_cmd_from_expanding_percent(self):
        self.assertEqual(restore.native_arg("%PATH%", batch=True), '"%%cd:~,%PATH%%cd:~,%"')
        self.assertEqual(restore.native_arg("100%", batch=False), '"100%"')
        for bad in ('a"b', "a\nb", "a\rb", "a\x00b"):
            with self.assertRaisesRegex(ValueError, "double quotes or newlines"):
                restore.native_arg(bad)

    def test_prefers_powershell_7(self):
        # By name: wt never has to quote a path, and WSL never hands it a /mnt path.
        for found in ("C:\\Program Files\\PowerShell\\7\\pwsh.exe", "/mnt/c/Program Files/PowerShell/7/pwsh.exe"):
            with mock.patch.object(restore.shutil, "which", return_value=found) as which:
                self.assertEqual(restore.windows_powershell(), "pwsh.exe")
            which.assert_called_once_with("pwsh.exe")
        with mock.patch.object(restore.shutil, "which", return_value=None):
            self.assertEqual(restore.windows_powershell(), "powershell.exe")

    def test_cmd_shim_rejects_unc_folder_and_percent_path(self):
        session = {"cwd": "C:\\proj", "title": "t", "id": "abc"}
        with mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                mock.patch.object(restore.shutil, "which", return_value=None):
            for cwd in ("\\\\server\\share\\proj", "\\\\wsl.localhost\\Ubuntu\\home\\me", "//server/share"):
                with mock.patch.object(restore, "CLAUDE_BIN", "C:\\npm\\claude.cmd"), \
                        self.assertRaisesRegex(ValueError, "UNC"):
                    restore.launch_cmd(dict(session, cwd=cwd), "windows-terminal")
                for claude in ("C:\\bin\\claude.exe", "C:\\npm\\claude.ps1"):
                    with mock.patch.object(restore, "CLAUDE_BIN", claude):
                        restore.launch_cmd(dict(session, cwd=cwd), "windows-terminal")  # no error
            with mock.patch.object(restore, "CLAUDE_BIN", "C:\\100%\\claude.cmd"), \
                    self.assertRaisesRegex(ValueError, "expand"):
                restore.launch_cmd(session, "windows-console")

    def test_dry_run_lines_have_no_raw_untrusted_text(self):
        s = self.hostile_session()
        for terminal in ("windows-terminal", "windows-console"):
            lines = []
            with self.subTest(terminal=terminal), mock.patch.object(restore, "IS_WINDOWS", True), \
                    mock.patch.object(restore, "CLAUDE_BIN", "claude"), \
                    mock.patch.object(restore, "CLAUDE_ARGS", ""), \
                    mock.patch.object(restore.shutil, "which", return_value=None), \
                    mock.patch.object(restore.subprocess, "Popen") as popen:
                self.assertEqual(restore.launch([s], dry_run=True, terminal=terminal,
                                                log=lines.append), [])
                popen.assert_not_called()
            assert_no_raw(self, lines[0], [s["cwd"], s["title"], restore.wt_title(s["title"])])
            values, _ = ps_values(lines[0])
            if terminal == "windows-console":
                self.assertEqual(values[0], s["cwd"])  # Set-Location
            else:
                self.assertIn(restore.wt([restore.wt_title(s["title"])])[0], values)

    def test_shortcut_writer_has_no_raw_untrusted_text(self):
        folder = "C:\\x" + HOSTILE
        with mock.patch.object(restore, "IS_WINDOWS", False), \
                mock.patch.object(restore.subprocess, "run") as run:
            restore.windows_shortcut("powershell.exe", folder + "\\python.exe", '"a" ' + HOSTILE,
                                     folder, folder + "\\x.lnk")
        ps = run.call_args[0][0][3]
        assert_no_raw(self, ps, [folder])
        values, _ = ps_values(ps)
        self.assertEqual(values[:4], [folder + "\\x.lnk", folder + "\\python.exe", '"a" ' + HOSTILE, folder])

    @unittest.skipIf(os.name == "nt", "builds a POSIX clone path")
    def test_wsl_install_encodes_the_clone_path(self):
        me = "/home/me/x" + HOSTILE + "/cc-session-restore"
        with mock.patch.object(restore, "IS_WSL", True), \
                mock.patch.object(restore, "__file__", me), \
                mock.patch.object(restore, "ephemeral_install", return_value=False), \
                mock.patch.object(restore, "windows_programs_dir",
                                  return_value=Path(tempfile.gettempdir()) / "no-such-programs"), \
                mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}), \
                mock.patch.object(restore, "windows_shortcut") as shortcut, \
                mock.patch("builtins.print"):
            restore.install()
        arguments = shortcut.call_args[0][2]
        script = base64.b64decode(arguments.split("-EncodedCommand ")[1]).decode("utf-16-le")
        self.assertTrue(script.startswith("Start-Process wsl.exe -WindowStyle Hidden -ArgumentList "))
        assert_no_raw(self, script, [me, str(Path(me).parent)])
        folder = Path(me).resolve().parent  # macOS: /home resolves to /System/Volumes/Data/home
        values, _ = ps_values(script)
        self.assertEqual(values, ['-d Ubuntu --cd "%s" -- "%s" "./cc-session-restore" --gui'
                                  % (folder, sys.executable or "python3")])

    def test_native_safety_check(self):
        for bad in ("", 'a"b', "C:\\a b\\"):
            self.assertFalse(restore.ps_native_safe(bad))
        for good in ("C:\\", "a b", "x\\"):
            self.assertTrue(restore.ps_native_safe(good))

    def fake_kernel32(self, created_ms, exit_code=259, open_ok=True, times_ok=True):
        ticks = int(created_ms) * 10000 + 116444736000000000
        calls = []

        def open_process(access, inherit, pid):
            calls.append(("open", access, pid))
            return 1234 if open_ok else None

        def exit_code_process(h, code):
            code._obj.value = exit_code
            return 1

        def process_times(h, created, exited, kernel, user):
            created._obj.low, created._obj.high = ticks & 0xffffffff, ticks >> 32
            return 1 if times_ok else 0

        def close(h):
            calls.append(("close", h))
            return 1

        k32 = mock.Mock(spec=["OpenProcess", "GetExitCodeProcess", "GetProcessTimes", "CloseHandle"])
        k32.OpenProcess, k32.GetExitCodeProcess = open_process, exit_code_process
        k32.GetProcessTimes, k32.CloseHandle = process_times, close
        return k32, calls

    def alive(self, k32, started_ms, last_error=0):
        import ctypes
        with mock.patch.object(restore, "_win_dll", return_value=k32) as dll, \
                mock.patch.object(ctypes, "get_last_error", return_value=last_error, create=True):
            result = restore._alive_windows(4242, started_ms)
        dll.assert_called_with("kernel32")
        return result

    def test_alive_windows_checks_creation_time_for_pid_reuse(self):
        started = 1_700_000_000_000
        k32, calls = self.fake_kernel32(started - 500)
        self.assertTrue(self.alive(k32, started))
        self.assertEqual(calls, [("open", 0x1000, 4242), ("close", 1234)])
        k32, _ = self.fake_kernel32(started + restore.PID_REUSE_SLACK_MS - 1)
        self.assertTrue(self.alive(k32, started))
        k32, calls = self.fake_kernel32(started + restore.PID_REUSE_SLACK_MS + 1000)
        self.assertFalse(self.alive(k32, started))  # pid reused by a newer process
        self.assertIn(("close", 1234), calls)
        k32, _ = self.fake_kernel32(started + 3600 * 1000)
        self.assertTrue(self.alive(k32, 0))  # no startedAt: can't check
        k32, _ = self.fake_kernel32(started + 3600 * 1000, times_ok=False)
        self.assertTrue(self.alive(k32, started))
        k32, _ = self.fake_kernel32(started, exit_code=0)
        self.assertFalse(self.alive(k32, started))
        k32, _ = self.fake_kernel32(started, open_ok=False)
        self.assertTrue(self.alive(k32, started, last_error=5))  # access denied
        self.assertFalse(self.alive(k32, started, last_error=87))  # no such process

    def test_is_alive_passes_started_at(self):
        with mock.patch.object(restore, "IS_WINDOWS", True), \
                mock.patch.object(restore, "boot_time", return_value=None), \
                mock.patch.object(restore, "_alive_windows", return_value=False) as alive:
            self.assertFalse(restore.is_alive({"pid": 7, "startedAt": 123}))
        alive.assert_called_once_with(7, 123)


if __name__ == "__main__":
    unittest.main()
