import os
import unittest
from unittest.mock import patch

from fixtures import Fixture, load_app

DAY = 86400
NOW = 1800000000


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app()
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        for name, value in (("PROJECTS", self.fx.config / "projects"),
                            ("REGISTRY", self.fx.registry), ("TEMP_DIRS", set())):
            p = patch.object(self.app, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("boot_time", NOW), ("is_alive", False)):
            p = patch.object(self.app, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_title_priority(self):
        custom = {"type": "custom-title", "customTitle": "Custom"}
        ai = [{"type": "ai-title", "aiTitle": "Earlier AI"},
              {"type": "ai-title", "aiTitle": "Latest AI"}]
        cases = [("user", [custom] + ai, "User", "user", "User"),
                 ("custom", [custom] + ai, "Derived", "auto", "Custom"),
                 ("ai", ai, "Derived", "auto", "Latest AI"),
                 ("derived", [], "Derived", "auto", "Derived"),
                 ("folder", [], None, None, self.fx.cwd.name)]
        for sid, lines, name, source, expected in cases:
            self.fx.transcript(sid, NOW, lines)
            if name:
                self.fx.session(sid, NOW, name=name, nameSource=source)
        found = {s["id"]: s["title"] for s in self.app.recent_sessions()}
        self.assertEqual(found, {row[0]: row[-1] for row in cases})

    def test_latest_ai_title_is_read_from_large_transcript_tail(self):
        path = self.fx.transcript("large", NOW, [
            {"type": "ai-title", "aiTitle": "Earlier AI"},
            {"type": "assistant", "text": "x" * (self.app.TAIL_BYTES + self.app.CHUNK)},
            {"type": "ai-title", "aiTitle": "Latest tail AI"}])
        self.assertGreater(path.stat().st_size, self.app.CHUNK + self.app.TAIL_BYTES)
        self.assertEqual(self.app.recent_sessions()[0]["title"], "Latest tail AI")

    def test_noninteractive_and_missing_folders_skipped(self):
        self.fx.transcript("sdk", NOW, entrypoint="sdk")
        self.fx.transcript("background", NOW, entrypoint="background")
        self.fx.transcript("missing", NOW, cwd=self.fx.root / "absent")
        self.fx.transcript("temporary", NOW)
        self.assertEqual([s["id"] for s in self.app.recent_sessions()], ["temporary"])
        with patch.object(self.app, "TEMP_DIRS", {os.path.normcase(str(self.fx.cwd))}):
            self.assertEqual(self.app.recent_sessions(), [])

    def test_registry_background_not_prechecked_and_running_wins(self):
        self.fx.transcript("background", NOW)
        self.fx.session("background", NOW, kind="background")
        self.fx.transcript("running", NOW)
        self.fx.session("running", NOW)
        with patch.object(self.app, "is_alive", side_effect=lambda d: d["sessionId"] == "running"):
            sessions = {s["id"]: s for s in self.app.recent_sessions()}
        self.assertFalse(sessions["background"]["was_open"])
        self.assertTrue(sessions["running"]["running"])
        self.assertEqual(self.app.precheck(list(sessions.values())), set())

    def test_transcript_reuse_one_hour_boundary(self):
        self.fx.session("boundary", NOW)
        self.fx.transcript("boundary", NOW + 3600)
        self.fx.session("reused", NOW)
        self.fx.transcript("reused", NOW + 3601)
        found = {s["id"]: s for s in self.app.recent_sessions()}
        self.assertTrue(found["boundary"]["was_open"])
        self.assertFalse(found["reused"]["was_open"])
        self.assertEqual(self.app.precheck(list(found.values())), {"boundary"})

    def test_precheck_seven_day_boundary(self):
        rows = [self.row("new", NOW), self.row("edge", NOW - 7 * DAY),
                self.row("old", NOW - 7 * DAY - 1)]
        self.assertEqual(self.app.precheck(rows), {"new", "edge"})

    def test_precheck_fourteen_day_boundary(self):
        rows = [self.row("new", NOW - 10 * DAY), self.row("edge", NOW - 14 * DAY),
                self.row("old", NOW - 14 * DAY - 1)]
        self.assertEqual(self.app.precheck(rows), {"new", "edge"})

    def test_limit_keeps_running_and_prechecked_beyond_count(self):
        rows = [self.row("first", NOW), self.row("second", NOW),
                self.row("keep", NOW), self.row("running", NOW, running=True)]
        self.assertEqual([s["id"] for s in self.app.limit(rows, 1, {"keep"})],
                         ["first", "keep", "running"])
        self.assertEqual(len(self.app.limit(rows, 0, {"keep"})), 2)

    def test_malformed_registry_and_transcript_lines(self):
        (self.fx.registry / "broken.json").write_text("{", encoding="utf-8")
        (self.fx.registry / "array.json").write_text("[]", encoding="utf-8")
        path = self.fx.transcript("valid", NOW, [{"type": "ai-title", "aiTitle": "Good"}])
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"cwd":broken\n["cwd"]\n{"type":"ai-title",\n')
        self.assertEqual([(s["id"], s["title"]) for s in self.app.recent_sessions()],
                         [("valid", "Good")])

    def test_malformed_or_no_cwd_transcripts_are_skipped(self):
        (self.fx.projects / "broken.jsonl").write_text(
            '{"cwd":broken\n["cwd"]\n{"type":"ai-title",\n', encoding="utf-8")
        (self.fx.projects / "no-cwd.jsonl").write_text(
            '{"type":"ai-title","aiTitle":"No working directory"}\n', encoding="utf-8")
        self.assertEqual(self.app.recent_sessions(), [])

    @staticmethod
    def row(sid, seen, running=False):
        return {"id": sid, "seen": seen, "was_open": True, "running": running}


class LivenessTests(unittest.TestCase):
    """A resumed session keeps its original startedAt, which can predate the boot."""

    def setUp(self):
        self.app = load_app()
        p = patch.object(self.app, "boot_time", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def windows_alive(self, entry):
        with patch.object(self.app, "IS_WINDOWS", True), \
                patch.object(self.app, "_alive_windows", return_value=True) as alive:
            return self.app.is_alive(entry), alive

    def test_resumed_session_uses_latest_timestamp(self):
        before, after = (NOW - 2 * DAY) * 1000, (NOW + 600) * 1000
        result, alive = self.windows_alive({"pid": 7, "startedAt": before, "updatedAt": after})
        self.assertTrue(result)
        alive.assert_called_once_with(7, after)
        result, alive = self.windows_alive({"pid": 7, "startedAt": before, "statusUpdatedAt": after})
        self.assertTrue(result)
        alive.assert_called_once_with(7, after)

    def test_entry_last_written_before_boot_is_dead(self):
        before = (NOW - 2 * DAY) * 1000
        for entry in ({"pid": 7, "startedAt": before},
                      {"pid": 7, "startedAt": before, "updatedAt": before + 1000}):
            result, alive = self.windows_alive(entry)
            self.assertFalse(result)
            alive.assert_not_called()

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs procfs")
    def test_resumed_session_on_procfs(self):
        with open("/proc/self/stat") as f:
            start_ticks = f.read().rsplit(")", 1)[1].split()[19]
        with open("/proc/stat") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        before, after = (boot - DAY) * 1000, (boot + 120) * 1000
        entry = {"pid": os.getpid(), "procStart": start_ticks, "startedAt": before}
        with patch.object(self.app, "boot_time", return_value=boot):
            self.assertFalse(self.app.is_alive(entry))
            self.assertTrue(self.app.is_alive(dict(entry, updatedAt=after)))
            self.assertFalse(self.app.is_alive(dict(entry, updatedAt=after, procStart="1")))


if __name__ == "__main__":
    unittest.main()
