# Native Windows verification

Run the stdlib suite from the repository root:

```powershell
python -m unittest discover -s tests -p test_windows.py -v
```

The `Native Windows launchers` workflow runs it on `windows-latest` with Python 3.8 and 3.13. Tests never start Windows Terminal, open a console window or browser, activate a shortcut, or read real Claude sessions. They replace Claude with temporary fake commands: an npm-style `.cmd` shim, a `.ps1`, and a real `.exe` built from pip's console-script launcher. The exact generated command runs with captured output and `CREATE_NO_WINDOW` in place of `CREATE_NEW_CONSOLE`, once under Windows PowerShell 5.1 and once under PowerShell 7 (preinstalled on the runners). Test input closes the `-NoExit` PowerShell after the fake command exits.

Coverage includes:

- npm-style `.cmd` resolution through `PATH`, received argv and working folder;
- the same argv reaching a `.cmd` shim (through `cmd` and its `%*`) and an `.exe`, from both the console command and the Windows Terminal tab command: spaces, `&`, `^`, `|`, `<`, `>`, `%VAR%` of a defined variable, `!`, parentheses, apostrophes, non-ASCII text, empty arguments and trailing backslashes;
- the `.cmd` case again with a per-user `AutoRun` (`cd /d %TEMP%`) and `DelayedExpansion=1` set for the test and restored afterwards;
- a missing session folder stopping before the fake command runs;
- a session folder reached by UNC path (`\\localhost\C$\...`) with the `.exe`, and the up-front error for a `.cmd` shim there;
- Windows extra-argument splitting, including quotes inside `--flag="two words"`;
- running the printed PowerShell dry-run command from a different working folder;
- console fallback flags and inherited keyboard/screen handles (mocked, without opening a window);
- Windows Terminal argv and semicolon escaping (construction only);
- live, terminated and invalid PIDs, 64-bit process handles and boot time;
- a real `.lnk` created and read back through `WScript.Shell` entirely in a temporary directory, and mocked `--install` selection of `pythonw.exe` or `python.exe`.

The explicit `.ps1` integration check skips when the machine blocks unsigned scripts. It does not change execution policy. The `.cmd` and `.exe` paths remain covered independently. Literal double quotes or newlines inside arguments for a native command are rejected before launching, as is a `.cmd` path containing `%`, rather than passed through ambiguous syntax.

## Remaining human desktop checks

Use fake Claude commands and fake session data for these checks too:

1. Windows Terminal: verify that a new tab appears in the named window, the title and original folder are correct, a semicolon in a title/folder stays literal, and several selected sessions open in separate tabs.
2. Console fallback: verify that a visible new console accepts keyboard input, displays output and stays open at a PowerShell prompt after the fake command finishes.
3. Start menu: inspect the installed shortcut target, activate it and verify that the picker starts without a console flash. The automated test inspects a temporary shortcut but never creates or activates the real Start menu entry.
4. If using an explicitly configured `.ps1` shim, verify it under the machine's existing execution policy.

The tab runs `-NoProfile -NoExit -EncodedCommand`: a script in which every value is a base64 PowerShell literal, so profiles and PowerShell syntax cannot reinterpret session data. Native commands are called in a scope with `$PSNativeCommandArgumentPassing = 'Legacy'`, so PowerShell 7 builds the same command line as 5.1, with each argument already quoted. A `.cmd`/`.bat` runs through an explicit `cmd /d /v:off /s /c`, so AutoRun hooks and delayed expansion cannot change folder or arguments, and each `%` gets an empty `%cd:~,%` in front so that single parse cannot expand variables (the technique Rust's standard library uses). `Set-Location` uses `-ErrorAction Stop`, so a missing session folder stops the script before Claude starts. Nothing relies on an already-running Windows Terminal server inheriting the picker's environment.
