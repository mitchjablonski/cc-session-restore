# Contributing

Thanks for helping. Bug reports, fixes and reports from platforms we haven't tested are all welcome.

## Ground rules

- **One file, standard library only.** The whole tool is `cc-session-restore`. Don't add runtime dependencies, extra modules or a package layout. People run it straight from a clone.
- **Python 3.8 or newer.** Don't use anything newer than 3.8, such as `match`, `str.removeprefix`, `list[str]`-style annotations or the `|` union operator. Check your change with an old interpreter, after setting up the fake config folder below so `list` doesn't show your real sessions:

  ```bash
  uv run --python 3.8 python ./cc-session-restore --help
  CLAUDE_CONFIG_DIR="$T/claude" uv run --python 3.8 python ./cc-session-restore list
  ```

- **No real session data.** Never commit real session names, ids, transcripts or paths, including in tests, screenshots and issue text. Use made-up data like the example below.
- **One pull request per issue**, against `main`.

## Testing without opening windows

The tool opens terminal windows and a browser for real. While you work on it, point it at fake data and a fake `claude`, and keep it away from your desktop.

The unit tests do this for you and run on CI: `python3 -m unittest discover -s tests`. Don't run `--install`, `--autostart` or `--uninstall` on your own machine to test them. They write to your real Start menu, Startup folder, app menu or LaunchAgents. `tests/test_install.py` covers them with a fake HOME and APPDATA.

### 1. A fake config folder

From the repository root, run `bash` to start a separate shell for the walkthrough. Set `CLAUDE_CONFIG_DIR` to a synthetic fixture so the tool reads only the demo session:

```bash
T=$(mktemp -d "$HOME/.ccsr-demo.XXXXXXXX") || exit 1
readonly T
trap 'rm -rf -- "$T"' EXIT
P="$T/project"
ID=11111111-2222-3333-4444-555555555555
mkdir -p "$T/claude/projects/demo" "$T/claude/sessions" "$P"

# A transcript: its first line with a cwd gives the folder; entrypoint must be "cli".
{
  python3 -c 'import json, sys; print(json.dumps({"type": "user", "cwd": sys.argv[1], "entrypoint": "cli"}))' "$P"
  printf '%s\n' '{"type":"custom-title","customTitle":"demo session"}'
} > "$T/claude/projects/demo/$ID.jsonl"

# A leftover registry file whose process started long before the last boot,
# so the session shows as "was open" and gets pre-checked.
printf '{"pid":999999,"sessionId":"%s","startedAt":1000000000000,"entrypoint":"cli","kind":"interactive"}\n' \
  "$ID" > "$T/claude/sessions/999999.json"

export CLAUDE_CONFIG_DIR="$T/claude"
```

The project must be outside the OS temp directories (`/tmp`, `/private/tmp`, `/var/folders` and the system temp directory). When you exit the shell, the trap removes the fixture directory created by `mktemp`.

### 2. A fake `claude`

`CC_SESSION_RESTORE_CLAUDE_BIN` replaces the `claude` command. Use a script that just records how it was called, and give its full path, because sessions start in a login shell with its own `PATH`:

```bash
cat > "$T/fake-claude" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >> "$(dirname "$0")/calls.log"
SH
chmod +x "$T/fake-claude"
export CC_SESSION_RESTORE_CLAUDE_BIN="$T/fake-claude"
unset CC_SESSION_RESTORE_CLAUDE_ARGS
```

### 3. `--dry-run`

`--dry-run` prints the launch command for each session instead of running it. Use `--terminal` to see what any launcher would run, even one you don't have:

```bash
./cc-session-restore list
./cc-session-restore --json
./cc-session-restore -y --dry-run --terminal kitty
./cc-session-restore --dry-run --terminal iterm --open "$ID"
```

`--dry-run` has no effect on `--gui`.

### 4. The web page: `--gui --no-browser`

`--no-browser` prints the page's URL and leaves the server running in the foreground:

```bash
./cc-session-restore --gui --no-browser
```

Open the printed URL in a browser and keep it private. Inspect the synthetic session without clicking **Open**, which launches sessions. Stop the server with Ctrl+C when you finish.

For automated checks that leave the browser closed and mock launches, run `python3 -m unittest discover -s tests -p 'test_gui*.py'`. The tests exercise the one-time link, session cookie and `X-CCSR-Token` header.

### 5. Real launches in a private tmux server

On Linux, macOS and WSL, use a tmux server with a socket inside the fixture directory to keep real launches in the walkthrough. Force `CC_SESSION_RESTORE_TERMINAL=tmux` because WSL can pick Windows Terminal before checking `$TMUX`.

```bash
(
  socket="$T/tmux.sock"
  unset TMUX
  tmux -S "$socket" -f /dev/null new-session -d -s ccsr-test || exit 1
  trap 'tmux -S "$socket" kill-server' EXIT
  export TMUX="$socket,0,0"
  export CC_SESSION_RESTORE_TERMINAL=tmux
  ./cc-session-restore -y --dry-run              # check: it must print only tmux commands
  ./cc-session-restore -y
  sleep 2
  cat "$T/calls.log"                            # --resume 1111...
)
```

Each session starts in a login shell, which can take a moment, so give it a second or two before reading the log. The fake `claude` exits straight away, so its tmux window closes again.

## Reporting bugs

Use the [bug report form](https://github.com/mitchjablonski/cc-session-restore/issues/new?template=bug_report.yml). For security problems, follow [SECURITY.md](SECURITY.md) and keep the details private.
