#!/usr/bin/env python3
"""macOS checks for cc-session-restore, run by .github/workflows/macos.yml.

Never opens a terminal window: AppleScript is only compiled (osacompile), and
the only script that runs (osascript) is `return "<string literal>"`, which
talks to no application. Refuses to run anywhere but macOS on CI.
"""
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if sys.platform != "darwin" or not os.environ.get("CI"):
    sys.exit("macos_ci.py only runs on macOS CI runners (it calls --install).")

TOOL = Path(__file__).resolve().parent.parent / "cc-session-restore"
WORK = Path(tempfile.mkdtemp(dir=os.environ.get("RUNNER_TEMP") or Path.home()))
FAKE_BIN = WORK / "fake claude"
RECORD = WORK / "record.json"
FAKE_BIN.write_text("#!/bin/sh\n" f"exec {shlex.quote(sys.executable)} -c "
                    + shlex.quote("import json,os,sys; json.dump({'pwd': os.getcwd(), 'args': sys.argv[1:]}, "
                                  f"open({str(RECORD)!r}, 'w'))") + ' "$@"\n')
FAKE_BIN.chmod(0o755)
os.environ["CC_SESSION_RESTORE_CLAUDE_BIN"] = str(FAKE_BIN)
os.environ.pop("CC_SESSION_RESTORE_CLAUDE_ARGS", None)

loader = importlib.machinery.SourceFileLoader("csr", str(TOOL))
spec = importlib.util.spec_from_loader("csr", loader)
csr = importlib.util.module_from_spec(spec)
loader.exec_module(csr)
assert csr.IS_MAC

FAILS = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, **kw)


# ------------------------------------------------------------ hostile names
PWNED = "PWNED"  # relative: folder names can't hold a "/"


def pwned():
    return any(WORK.rglob(PWNED))
HOSTILE = [
    'double "quote"',
    "back\\slash",
    "trailing\\",
    "single 'quote'",
    "dollar $HOME ${HOME} $(touch {p})",
    "backtick `touch {p}`",
    "semi; touch {p}; #",
    'as "& (do shell script "touch {p}") & "',
    'as \\" & (do shell script "touch {p}") & \\"',
    "and && touch {p} || touch {p}",
    "glob * ? [a] ~ !! !$ %1",
    "non-ascii ünïcødé 日本語 🎉 é",
    "-dash leading",
]
HOSTILE = [h.replace("{p}", PWNED) for h in HOSTILE]
REFUSED = ["new\nline", "ctrl\x03c rm -rf ~\r", "tab\there", "esc\x1b[31m", "del\x7f", "c1\x9b"]
SHELLS = [s for s in ("/bin/zsh", "/bin/bash", "/bin/sh", shutil.which("fish")) if s and Path(s).exists()]
check(len(SHELLS) >= 3, f"shells to test with: {SHELLS}")


def osacompile(script, name):
    out = WORK / (name + ".scpt")
    r = run(["osacompile", "-o", str(out), "-e", script])
    check(r.returncode == 0 and out.exists(), f"osacompile {name}" + (f": {r.stderr.strip()}" if r.returncode else ""))
    return r.returncode == 0


root = WORK / "projects root"
root.mkdir()
for i, name in enumerate(HOSTILE):
    folder = root / name
    folder.mkdir()
    s = {"id": f"0000-{i}", "cwd": str(folder), "title": name + ' "title" `x` $(y)'}
    typed = "cd " + csr.typed_quote(str(folder)) + " && " + csr.claude_cmd(s)
    literal = csr.applescript_str(typed)
    for terminal in ("macos-terminal", "iterm"):
        argv, kw = csr.launch_cmd(s, terminal)
        check(argv[:2] == ["osascript", "-e"] and len(argv) == 3 and kw == {}, f"{terminal} argv shape [{name!r}]")
        check(literal in argv[2], f"{terminal} script carries the command literal [{name!r}]")
        osacompile(argv[2], f"{terminal}-{i}")
    # The AppleScript literal decodes back to exactly the command we meant to type...
    r = run(["osascript", "-e", "return " + literal], cwd=str(WORK))
    check(r.returncode == 0 and r.stdout.rstrip("\n") == typed, f"AppleScript literal round-trips [{name!r}]")
    # ...and every shell that might receive it cds to the folder and runs claude, nothing else.
    for sh in SHELLS:
        RECORD.unlink(missing_ok=True)
        r = run([sh, "-c", typed], cwd=str(WORK))
        rec = json.loads(RECORD.read_text()) if RECORD.exists() else {}
        check(r.returncode == 0 and os.path.realpath(rec.get("pwd", "")) == os.path.realpath(folder)
              and rec.get("args") == ["--resume", s["id"]],
              f"{Path(sh).name} runs it in the right folder [{name!r}] {r.stderr.strip()[:200]}")
    check(not pwned(), f"no injection [{name!r}]")

for name in REFUSED:
    s = {"id": "0000-x", "cwd": "/Users/x/" + name, "title": "t"}
    for terminal in ("macos-terminal", "iterm"):
        try:
            csr.launch_cmd(s, terminal)
            check(False, f"{terminal} refuses control characters [{name!r}]")
        except ValueError:
            check(True, f"{terminal} refuses control characters [{name!r}]")
    errors = csr.launch([s], dry_run=True, terminal="iterm", log=lambda *_: None)
    check(len(errors) == 1, f"launch() reports a refused folder instead of crashing [{name!r}]")

# End to end through the CLI: a fake config dir, --dry-run --open, compile what it prints.
config = WORK / "config"
(config / "projects" / "p").mkdir(parents=True)
(config / "sessions").mkdir()
evil = root / HOSTILE[7]
(config / "projects" / "p" / "abcd-1234.jsonl").write_text(
    json.dumps({"cwd": str(evil), "entrypoint": "cli"}) + "\n"
    + json.dumps({"type": "ai-title", "aiTitle": 'Evil "title" `touch %s` $(touch %s) \\' % (PWNED, PWNED)}) + "\n")
for terminal in ("macos-terminal", "iterm"):
    r = run([sys.executable, str(TOOL), "--dry-run", "--terminal", terminal, "--open", "abcd-1234"],
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(config)}, cwd=str(WORK))
    # The script spans several lines inside one shell-quoted argument.
    try:
        argv = shlex.split(r.stdout)
    except ValueError:
        argv = []
    check(r.returncode == 0 and argv[:2] == ["osascript", "-e"] and len(argv) == 3,
          f"--dry-run --terminal {terminal} prints one osascript command: {r.stdout[:300]!r} {r.stderr[:300]!r}")
    if len(argv) == 3:
        osacompile(argv[2], f"cli-{terminal}")
check(not pwned(), "no injection from the CLI path")

# ------------------------------------------------------------ detect_terminal
saved = {k: os.environ.get(k) for k in ("TERM_PROGRAM", "TMUX", "CC_SESSION_RESTORE_TERMINAL")}
os.environ.pop("TMUX", None)
os.environ.pop("CC_SESSION_RESTORE_TERMINAL", None)
os.environ["TERM_PROGRAM"] = "iTerm.app"
check(csr.detect_terminal() == "iterm", "detect_terminal: inside iTerm2")
os.environ["TERM_PROGRAM"] = "Apple_Terminal"
check(csr.detect_terminal() == "macos-terminal", "detect_terminal: inside Terminal")
os.environ.pop("TERM_PROGRAM")
has_iterm = Path("/Applications/iTerm.app").exists()
check(csr.detect_terminal() == ("iterm" if has_iterm else "macos-terminal"),
      f"detect_terminal: elsewhere, iTerm2 installed={has_iterm}")
for k, v in saved.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v

# ------------------------------------------------------------ liveness
bt = csr.boot_time()
now = time.time()
up = run(["sysctl", "-n", "kern.boottime"]).stdout.strip()
check(isinstance(bt, int) and now - 90 * 86400 < bt < now, f"boot_time() = {bt} ({up})")

live = subprocess.Popen(["sleep", "120"])
dead = subprocess.Popen(["true"])
dead.wait()
ms = lambda t: int(t * 1000)
time.sleep(1)
check(csr.is_alive({"pid": live.pid, "startedAt": ms(time.time())}), "is_alive: live pid")
check(csr.is_alive({"pid": os.getpid(), "startedAt": ms(time.time())}), "is_alive: own pid")
check(csr.is_alive({"pid": live.pid}), "is_alive: live pid, no startedAt")
check(not csr.is_alive({"pid": dead.pid, "startedAt": ms(time.time())}), "is_alive: dead pid")
check(not csr.is_alive({"pid": live.pid, "startedAt": ms(bt - 3600)}), "is_alive: started before boot")
check(csr.is_alive({"pid": live.pid, "startedAt": ms(bt - 3600), "updatedAt": ms(time.time())}),
      "is_alive: resumed session (startedAt before boot, updated since)")
check(not csr.is_alive({"pid": live.pid, "startedAt": ms(time.time() - 600)}),
      "is_alive: pid reused by a newer process")
check(csr.is_alive({"pid": 1, "startedAt": ms(bt + 1)}), "is_alive: other user's process (launchd)")
for bad in (0, -1, True, "123", None):
    check(not csr.is_alive({"pid": bad}), f"is_alive: rejects pid {bad!r}")
age = csr._proc_age(live.pid)
check(age is not None and 0 <= age < 30, f"_proc_age(sleep) = {age}")
check(csr._proc_age(1) is not None and csr._proc_age(1) > 30, f"_proc_age(1) = {csr._proc_age(1)}")
live.kill()

# ------------------------------------------------------------ --install
home = WORK / "home"
home.mkdir()
repo = WORK / "repo it's \"odd\" $x `y`"
repo.mkdir()
shutil.copy2(TOOL, repo / TOOL.name)
for env_extra, want_iterm in (({"TERM_PROGRAM": "Apple_Terminal"}, False), ({"TERM_PROGRAM": "iTerm.app"}, True)):
    env = {k: v for k, v in os.environ.items() if k not in ("CC_SESSION_RESTORE_TERMINAL", "TMUX")}
    env.update(HOME=str(home), **env_extra)
    r = run([sys.executable, str(repo / TOOL.name), "--install"], env=env)
    app = home / "Applications" / "Claude Code sessions.command"
    check(r.returncode == 0 and app.exists(), f"--install ({env_extra}) {r.stderr.strip()}")
    if not app.exists():
        continue
    text = app.read_text()
    print(text)
    mode = app.stat().st_mode
    check(mode & stat.S_IXUSR and mode & stat.S_IXGRP and mode & stat.S_IXOTH, f".command is executable ({oct(mode)})")
    check(text.startswith("#!/bin/sh\n"), ".command has a /bin/sh shebang")
    check(("CC_SESSION_RESTORE_TERMINAL" in text) == want_iterm, f".command pins iTerm2 only when installed from it")
    check(run(["/bin/sh", "-n", str(app)]).returncode == 0, ".command passes sh -n")
    r = run([str(app), "--help"], env={**env, "TERM_PROGRAM": ""})
    check(r.returncode == 0 and "cc-session-restore" in r.stdout and "--gui" in r.stdout, ".command --help runs the tool")
    r = run(["/bin/sh", "-c", 'exec "$1" --help', "sh", str(app)], env={**env, "CC_SESSION_RESTORE_TERMINAL": "x"})
    check(r.returncode == 0, ".command --help with CC_SESSION_RESTORE_TERMINAL set")

print(f"\n{len(FAILS)} failure(s)")
for f in FAILS:
    print("  " + f)
sys.exit(1 if FAILS else 0)
