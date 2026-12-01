"""Tests for skills/limit/scripts/limit.py.

No real codexbar, network or account data: a fake `codexbar` script is put on
PATH, HOME/CODEX_HOME/XDG_CONFIG_HOME point at a temporary folder, and the
live Claude endpoint is patched out.
"""

import contextlib
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "limit" / "scripts" / "limit.py"
spec = importlib.util.spec_from_file_location("limit_under_test", SCRIPT)
limit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(limit)
REAL_KEYCHAIN = limit._claude_keychain

NOW = datetime.fromisoformat("2026-11-29T23:00:00+00:00").timestamp()

# Real codexbar output as supplied; the pasted copy had one unbalanced brace,
# so "primary" is placed inside "usage" next to "secondary".
AGY_FIXTURE = [{"provider": "antigravity", "source": "cli", "usage": {"secondary": {"resetsAt": "1970-01-01T00:00:00Z", "usedPercent": 0, "windowMinutes": 300}, "updatedAt": "2026-11-29T22:57:26Z", "extraRateWindows": [{"id": "antigravity-quota-summary-gemini-5h", "title": "Gemini 5-hour", "window": {"usedPercent": 0.72, "windowMinutes": 300, "resetsAt": "2026-11-30T00:49:25Z"}}, {"id": "antigravity-quota-summary-gemini-weekly", "title": "Gemini weekly", "window": {"usedPercent": 0.18, "windowMinutes": 10080, "resetsAt": "2026-12-06T19:49:25Z"}}, {"id": "antigravity-quota-summary-3p-5h", "title": "Claude/GPT 5-hour", "window": {"usedPercent": 0, "windowMinutes": 300, "resetsAt": "1970-01-01T00:00:00Z"}}, {"id": "antigravity-quota-summary-3p-weekly", "title": "Claude/GPT weekly", "window": {"usedPercent": 0, "windowMinutes": 10080, "resetsAt": "1970-01-01T00:00:00Z"}}], "primary": {"usedPercent": 0.72, "windowMinutes": 300}}, "rateWindowLabels": {"secondary": "Claude and GPT", "primary": "Gemini Models"}}]

CLAUDE_FIXTURE = [{"provider": "claude", "source": "cli", "usage": {"accountEmail": "user@example.com", "loginMethod": "Example", "updatedAt": "2026-11-29T22:58:00Z", "primary": {"usedPercent": 12, "windowMinutes": 300, "resetsAt": "2026-11-30T02:00:00Z"}, "secondary": {"usedPercent": 64, "windowMinutes": 10080, "resetsAt": "2026-12-03T10:00:00Z"}}, "rateWindowLabels": {"primary": "Session", "secondary": "Weekly"}}]

CODEX_FIXTURE = [{"provider": "codex", "source": "oauth", "usage": {"updatedAt": "2026-11-29T22:59:00Z", "primary": {"usedPercent": 40, "windowMinutes": 300, "resetsAt": "2026-11-30T01:00:00Z"}, "secondary": {"usedPercent": 91, "windowMinutes": 10080, "resetsAt": "1970-01-01T00:00:00Z"}}, "rateWindowLabels": {"primary": "5h", "secondary": "Weekly"}}]

BLOCK_KEYS = {"source", "plan", "age_minutes", "stale", "status", "full", "pools",
              "models", "warnings", "windows"}
WINDOW_KEYS = {"name", "pool", "model", "used_percent", "resets_at", "resets_in", "window_minutes",
               "expired", "unused", "full", "valid", "unknown_reason"}


class LimitTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.bin, self.fix = root / "home", root / "bin", root / "fixtures"
        for path in (self.home, self.bin, self.fix):
            path.mkdir()
        env = {"HOME": str(self.home), "CODEX_HOME": str(root / "codex"),
               "XDG_CONFIG_HOME": str(root / "config"), "PATH": str(self.bin)}
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(limit, "_now", lambda: NOW),
            mock.patch.object(limit, "_fetch_claude_live_detailed",
                              lambda *_: (None, "network unreachable (test)")),
            # Never find the machine's real codexbar or read its real Keychain.
            mock.patch.object(limit, "CODEXBAR_FALLBACK_PATHS", ()),
            mock.patch.object(limit, "_claude_keychain", lambda: {}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        limit._CODEXBAR_FUTURES.clear()
        self.addCleanup(limit._CODEXBAR_FUTURES.clear)
        self.addCleanup(self.tmp.cleanup)

    def fake_codexbar(self, fixtures=None, exit_code=0, raw=None):
        """Install a fake codexbar that prints the fixture for --provider NAME."""
        for provider, payload in (fixtures or {}).items():
            (self.fix / f"{provider}.json").write_text(json.dumps(payload))
        body = (f"printf '%s' '{raw}'\n" if raw is not None else
                'p=""; prev=""\nfor a in "$@"; do [ "$prev" = "--provider" ] && p="$a"; prev="$a"; done\n'
                f'[ -f "{self.fix}/$p.json" ] && /bin/cat "{self.fix}/$p.json"\n')
        script = self.bin / "codexbar"
        script.write_text(f"#!/bin/sh\n{body}exit {exit_code}\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def claude_login(self, email):
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": email}}))

    def run_json(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(limit.main(["--json", *args]), 0)
        return json.loads(out.getvalue())

    def assert_schema(self, report):
        self.assertEqual(set(report), {"schema_version", "claude", "codex", "agy"})
        self.assertEqual(report["schema_version"], 1)
        for key in ("claude", "codex", "agy"):
            self.assertEqual(set(report[key]), BLOCK_KEYS, key)
            self.assertIn(report[key]["status"], {"ok", "partial", "unknown"})
            for window in report[key]["windows"]:
                self.assertEqual(set(window), WINDOW_KEYS, (key, window))
                self.assertEqual(window["valid"], window["unknown_reason"] is None)
                self.assertIsInstance(window["full"], bool)
                self.assertIsInstance(window["unused"], bool)


class AgyTests(LimitTestCase):
    def test_two_pools_and_unused_1970_reset(self):
        self.fake_codexbar({"antigravity": AGY_FIXTURE})
        block = limit.finalize(limit.read_agy())
        by_name = {w["name"]: w for w in block["windows"]}
        self.assertEqual(list(by_name), ["Gemini 5-hour", "Gemini weekly",
                                         "Claude/GPT 5-hour", "Claude/GPT weekly"])
        self.assertEqual(by_name["Gemini 5-hour"]["pool"], "gemini")
        self.assertEqual(by_name["Claude/GPT weekly"]["pool"], "claude-gpt")
        self.assertEqual(by_name["Gemini 5-hour"]["used_percent"], 0.72)
        self.assertEqual(by_name["Gemini weekly"]["used_percent"], 0.18)
        self.assertEqual(by_name["Gemini weekly"]["window_minutes"], 10080)
        self.assertTrue(by_name["Gemini 5-hour"]["valid"])
        self.assertTrue(by_name["Gemini weekly"]["valid"])
        # Chef decision (a): 1970 reset with 0% used is an unused window,
        # valid and empty, not unknown.
        for name in ("Claude/GPT 5-hour", "Claude/GPT weekly"):
            self.assertTrue(by_name[name]["valid"])
            self.assertTrue(by_name[name]["unused"])
            self.assertEqual(by_name[name]["used_percent"], 0)
            self.assertIsNone(by_name[name]["resets_at"])
        self.assertFalse(by_name["Gemini 5-hour"]["unused"])
        self.assertEqual(block["status"], "ok")
        self.assertEqual(block["pools"], {"gemini": {"status": "ok", "full": False},
                                          "claude-gpt": {"status": "ok", "full": False}})
        self.assertFalse(block["stale"])
        self.assertEqual(block["plan"], None)

    def test_1970_reset_with_usage_stays_unknown(self):
        fixture = json.loads(json.dumps(AGY_FIXTURE))
        fixture[0]["usage"]["extraRateWindows"][2]["window"]["usedPercent"] = 40
        self.fake_codexbar({"antigravity": fixture})
        block = limit.finalize(limit.read_agy())
        self.assertFalse(block["windows"][2]["valid"])
        self.assertEqual(block["pools"]["claude-gpt"]["status"], "partial")
        self.assertEqual(block["pools"]["gemini"]["status"], "ok")

    def test_primary_secondary_fallback(self):
        fixture = json.loads(json.dumps(AGY_FIXTURE))
        del fixture[0]["usage"]["extraRateWindows"]
        fixture[0]["usage"]["identity"] = {"loginMethod": "Pro"}
        self.fake_codexbar({"antigravity": fixture})
        block = limit.finalize(limit.read_agy())
        by_name = {w["name"]: w for w in block["windows"]}
        self.assertEqual(by_name["Gemini 5-hour"]["used_percent"], 0.72)
        self.assertTrue(by_name["Gemini 5-hour"]["valid"])
        self.assertTrue(by_name["Claude/GPT 5-hour"]["unused"])
        self.assertFalse(by_name["Gemini weekly"]["valid"])
        self.assertFalse(by_name["Claude/GPT weekly"]["valid"])
        self.assertEqual(block["plan"], "Pro")
        self.assertEqual(block["status"], "partial")

    def test_nameless_extra_windows_kept(self):
        fixture = json.loads(json.dumps(AGY_FIXTURE))
        window = {"usedPercent": 5, "windowMinutes": 300, "resetsAt": "2026-11-30T01:00:00Z"}
        fixture[0]["usage"]["extraRateWindows"] += [{"window": window}, {"window": window}]
        self.fake_codexbar({"antigravity": fixture})
        block = limit.finalize(limit.read_agy())
        self.assertEqual(len(block["windows"]), 6)
        self.assertEqual(len({w["name"] for w in block["windows"]}), 6)

    def test_full_window_marked(self):
        fixture = json.loads(json.dumps(AGY_FIXTURE))
        fixture[0]["usage"]["extraRateWindows"][1]["window"]["usedPercent"] = 100
        self.fake_codexbar({"antigravity": fixture})
        block = limit.finalize(limit.read_agy())
        self.assertTrue(block["windows"][1]["full"])
        self.assertTrue(block["windows"][1]["valid"])
        self.assertTrue(block["full"])
        self.assertTrue(block["pools"]["gemini"]["full"])
        self.assertFalse(block["pools"]["claude-gpt"]["full"])
        self.assertIn("FULL", limit.render({"claude": limit.finalize({}),
                                            "codex": limit.finalize({}), "agy": block}))

    def test_missing_window_is_unknown(self):
        fixture = json.loads(json.dumps(AGY_FIXTURE))
        fixture[0]["usage"]["extraRateWindows"] = fixture[0]["usage"]["extraRateWindows"][:1]
        self.fake_codexbar({"antigravity": fixture})
        block = limit.finalize(limit.read_agy())
        self.assertEqual(len(block["windows"]), 4)
        # Claude/GPT 5-hour falls back to usage.secondary (unused); the
        # weekly windows have no fallback and stay unknown.
        self.assertEqual([w["valid"] for w in block["windows"]], [True, False, True, False])
        self.assertTrue(any("not reported" in w for w in block["warnings"]))
        self.assertTrue(any("read from usage" in w for w in block["warnings"]))

    def test_stale_reading_is_unknown(self):
        self.fake_codexbar({"antigravity": AGY_FIXTURE})
        with mock.patch.object(limit, "_now", lambda: NOW + 3600):
            block = limit.finalize(limit.read_agy())
        self.assertTrue(block["stale"])
        self.assertEqual(block["status"], "unknown")


class ClaudeCodexTests(LimitTestCase):
    def test_claude_from_codexbar(self):
        self.fake_codexbar({"claude": CLAUDE_FIXTURE})
        self.claude_login("User@Example.com")
        block = limit.finalize(limit.read_claude())
        self.assertEqual([w["name"] for w in block["windows"]], ["Session (5-hour)", "Weekly (7-day)"])
        self.assertEqual([w["used_percent"] for w in block["windows"]], [12, 64])
        self.assertEqual(block["status"], "ok")
        self.assertEqual(block["source"], "codexbar CLI (cli)")

    def test_claude_other_account_rejected(self):
        self.fake_codexbar({"claude": CLAUDE_FIXTURE})
        self.claude_login("someone-else@example.com")
        block = limit.finalize(limit.read_claude())
        self.assertNotIn("codexbar", block["source"])
        self.assertEqual(block["status"], "unknown")
        self.assertTrue(any("live fetch failed" in w for w in block["warnings"]))

    def test_claude_observation_fallback(self):
        self.fake_codexbar({})
        obs = Path(self.tmp.name) / "obs.json"
        obs.write_text(json.dumps({"epoch": NOW - 60, "five": 18.0, "seven": 92.0}))
        block = limit.finalize(limit.read_claude(str(obs)))
        self.assertEqual([w["used_percent"] for w in block["windows"]], [18.0, 92.0])
        # Chef decision (b): a fresh observation is valid although the live
        # fetch failed.
        self.assertEqual(block["status"], "ok")
        self.assertEqual(block["source"], str(obs))

    def test_stale_claude_observation_ignored(self):
        self.fake_codexbar({})
        obs = Path(self.tmp.name) / "obs.json"
        obs.write_text(json.dumps({"epoch": NOW - 46 * 60, "five": 18.0, "seven": 92.0}))
        block = limit.finalize(limit.read_claude(str(obs)))
        self.assertNotEqual(block["source"], str(obs))
        self.assertEqual(block["status"], "unknown")

    def test_claude_cache_after_failed_live_fetch_is_unknown(self):
        self.fake_codexbar({})
        (self.home / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": {
            "fetchedAtMs": (NOW - 60) * 1000,
            "utilization": {"five_hour": {"utilization": 10, "resets_at": "2026-11-30T01:00:00Z"}}}}))
        block = limit.finalize(limit.read_claude())
        self.assertEqual(len(block["windows"]), 1)
        self.assertEqual(block["windows"][0]["unknown_reason"], "live fetch failed")

    def test_claude_identity_email_accepted(self):
        fixture = json.loads(json.dumps(CLAUDE_FIXTURE))
        usage = fixture[0]["usage"]
        usage["identity"] = {"accountEmail": usage.pop("accountEmail")}
        self.fake_codexbar({"claude": fixture})
        self.claude_login("user@example.com")
        block = limit.finalize(limit.read_claude())
        self.assertEqual(block["source"], "codexbar CLI (cli)")
        self.assertEqual(block["status"], "ok")

    def test_stale_codexbar_falls_back(self):
        fixture = json.loads(json.dumps(CODEX_FIXTURE))
        fixture[0]["usage"]["updatedAt"] = "2020-01-01T00:00:00Z"
        self.fake_codexbar({"codex": fixture})
        sessions = Path(os.environ["CODEX_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        event = {"type": "event_msg", "timestamp": "2026-11-29T22:59:00Z",
                 "payload": {"type": "token_count", "rate_limits": {
                     "primary": {"used_percent": 7, "window_minutes": 300, "resets_at": NOW + 3600},
                     "secondary": {"used_percent": 8, "window_minutes": 10080, "resets_at": NOW + 86400}}}}
        (sessions / "a.jsonl").write_text(json.dumps(event) + "\n")
        block = limit.finalize(limit.read_codex())
        self.assertEqual(block["source"], str(sessions / "a.jsonl"))
        self.assertEqual([w["used_percent"] for w in block["windows"]], [7, 8])

    def test_stale_codexbar_kept_when_nothing_else(self):
        fixture = json.loads(json.dumps(CODEX_FIXTURE))
        fixture[0]["usage"]["updatedAt"] = "2020-01-01T00:00:00Z"
        self.fake_codexbar({"codex": fixture})
        block = limit.finalize(limit.read_codex())
        self.assertIn("codexbar", block["source"])
        self.assertEqual(block["status"], "unknown")

    def test_over_100_percent_is_full_not_unknown(self):
        block = limit.finalize({"source": "live", "windows": [
            {"name": "5-hour", "used_percent": limit._percent(105), "expired": False}]})
        self.assertEqual(block["windows"][0]["used_percent"], 105)
        self.assertTrue(block["windows"][0]["valid"])
        self.assertTrue(block["full"])
        self.assertIsNone(limit._percent(-1))
        obs = Path(self.tmp.name) / "obs.json"
        obs.write_text(json.dumps({"epoch": NOW - 60, "five": 101, "seven": 50}))
        self.assertEqual(limit.read_claude_observation(str(obs))["five"], 101.0)

    def test_model_window_binds_only_its_model(self):
        out = {"source": "live", "windows": [], "warnings": []}
        limit._append_windows(out, {
            "five_hour": {"utilization": 20, "resets_at": "2026-11-30T01:00:00Z"},
            "seven_day": {"utilization": 40, "resets_at": "2026-12-03T01:00:00Z"},
            "seven_day_opus": {"utilization": 100, "resets_at": "2026-12-03T01:00:00Z"}})
        block = limit.finalize(out)
        self.assertEqual([w["model"] for w in block["windows"]], [None, None, "opus"])
        self.assertTrue(block["windows"][2]["full"])
        self.assertFalse(block["full"])
        self.assertEqual(block["models"], {"opus": {"status": "ok", "full": True}})
        # A provider-wide window at 100% still fills the block.
        out["windows"][0]["used_percent"] = 100
        self.assertTrue(limit.finalize(out)["full"])
        self.assertIsNone(limit._window_model("Claude/GPT weekly"))

    def test_codex_from_codexbar_with_1970_reset(self):
        self.fake_codexbar({"codex": CODEX_FIXTURE})
        block = limit.finalize(limit.read_codex())
        first, weekly = block["windows"]
        self.assertEqual((first["name"], first["used_percent"], first["valid"]), ("5h (5-hour)", 40, True))
        self.assertFalse(weekly["valid"])
        self.assertFalse(weekly["expired"])
        self.assertEqual(weekly["used_percent"], 91)
        self.assertEqual(block["status"], "partial")


class FailureTests(LimitTestCase):
    def test_codexbar_missing(self):
        report = self.run_json()
        self.assert_schema(report)
        self.assertEqual(report["agy"]["status"], "unknown")
        self.assertEqual(len(report["agy"]["windows"]), 4)
        self.assertTrue(all(not w["valid"] for w in report["agy"]["windows"]))
        self.assertIn("not installed", report["agy"]["warnings"][0])
        self.assertEqual(report["claude"]["status"], "unknown")
        self.assertEqual(report["codex"]["status"], "unknown")

    def test_codexbar_fails_with_garbage(self):
        self.fake_codexbar(exit_code=1, raw="boom")
        report = self.run_json()
        self.assert_schema(report)
        self.assertEqual(report["agy"]["status"], "unknown")
        self.assertIn("codexbar CLI failed", report["agy"]["warnings"][0])

    def test_codexbar_reports_provider_error(self):
        self.fake_codexbar({"antigravity": [{"provider": "antigravity", "error": "not signed in"}]})
        block = limit.finalize(limit.read_agy())
        self.assertEqual(block["status"], "unknown")
        self.assertIn("error", block["warnings"][0])

    def test_codexbar_error_message_in_claude_warnings(self):
        self.fake_codexbar({"claude": [{"provider": "claude", "source": "cli", "error": {
            "code": 1, "kind": "provider", "message": "No available fetch strategy for claude."}}]})
        block = limit.finalize(limit.read_claude())
        self.assertEqual(block["status"], "unknown")
        self.assertIn("No available fetch strategy for claude.", block["warnings"][0])

    def test_codexbar_error_message_in_codex_warnings(self):
        self.fake_codexbar({"codex": [{"provider": "codex", "error": {
            "message": "auth expired"}}]})
        block = limit.finalize(limit.read_codex())
        self.assertIn("auth expired", block["warnings"][0])

    def test_codexbar_gets_user(self):
        # The fake prints the fixture only when USER reaches it.
        (self.fix / "claude.json").write_text(json.dumps(CLAUDE_FIXTURE))
        script = self.bin / "codexbar"
        script.write_text(f'#!/bin/sh\n[ -n "$USER" ] && /bin/cat "{self.fix}/claude.json"\nexit 0\n')
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        self.claude_login("user@example.com")
        os.environ.pop("USER", None)
        with mock.patch.object(limit.getpass, "getuser", return_value="tester"):
            block = limit.finalize(limit.read_claude())
        self.assertEqual(block["status"], "ok")

    def test_codexbar_found_off_path(self):
        self.fake_codexbar({"codex": CODEX_FIXTURE})
        hidden = Path(self.tmp.name) / "local-bin"
        hidden.mkdir()
        (self.bin / "codexbar").rename(hidden / "codexbar")
        with mock.patch.object(limit, "CODEXBAR_FALLBACK_PATHS", (str(hidden / "codexbar"),)):
            block = limit.finalize(limit.read_codex())
        self.assertIn("codexbar", block["source"])

    def test_keychain_login_used_when_file_missing(self):
        login = {"accessToken": "secret-token", "subscriptionType": "max"}
        with mock.patch.object(limit, "_claude_keychain", lambda: login):
            self.assertEqual(limit._claude_oauth(), login)
            self.assertEqual(limit._claude_plan(), "max")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "file-token"}}))
        with mock.patch.object(limit, "_claude_keychain", side_effect=AssertionError):
            self.assertEqual(limit._claude_oauth()["accessToken"], "file-token")

    def test_expired_credentials_file_does_not_hide_keychain(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "old-token", "expiresAt": (NOW - 3600) * 1000}}))
        login = {"accessToken": "new-token", "expiresAt": (NOW + 3600) * 1000,
                 "subscriptionType": "max"}
        with mock.patch.object(limit, "_claude_keychain", lambda: login):
            self.assertEqual(limit._claude_token(), "new-token")
        # Both expired: the later one wins, and neither token is used.
        older = {"accessToken": "older", "expiresAt": (NOW - 7200) * 1000}
        with mock.patch.object(limit, "_claude_keychain", lambda: older):
            self.assertEqual(limit._claude_oauth()["accessToken"], "old-token")
            self.assertIsNone(limit._claude_token())

    def test_keychain_read_once_per_claude_reading(self):
        self.fake_codexbar({})
        calls = []
        login = {"accessToken": "secret-token", "subscriptionType": "max"}

        def keychain():
            calls.append(1)
            return login

        seen = []
        with mock.patch.object(limit, "_claude_keychain", keychain), \
                mock.patch.object(limit, "_fetch_claude_live_detailed",
                                  lambda oauth=None: (seen.append(oauth), (None, "test"))[1]):
            block = limit.read_claude()
        self.assertEqual(len(calls), 1)
        self.assertEqual(seen, [login])
        self.assertEqual(block["plan"], "max")

    def test_keychain_skipped_off_macos(self):
        with mock.patch.object(limit.sys, "platform", "linux"), \
                mock.patch.object(limit.subprocess, "run", side_effect=AssertionError):
            self.assertEqual(REAL_KEYCHAIN(), {})

    def test_keychain_secret_parsed_not_printed(self):
        secret = json.dumps({"claudeAiOauth": {"accessToken": "secret-token"}})
        done = mock.Mock(returncode=0, stdout=secret)
        out = io.StringIO()
        with mock.patch.object(limit.sys, "platform", "darwin"), \
                mock.patch.object(limit.subprocess, "run", return_value=done), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(REAL_KEYCHAIN(), {"accessToken": "secret-token"})
        self.assertEqual(out.getvalue(), "")

    def test_reader_crash_becomes_unknown(self):
        with mock.patch.object(limit, "read_agy", side_effect=RuntimeError("x")):
            report = self.run_json()
        self.assert_schema(report)
        self.assertEqual(report["agy"]["status"], "unknown")


class OutputTests(LimitTestCase):
    def test_json_schema_with_all_providers(self):
        self.fake_codexbar({"claude": CLAUDE_FIXTURE, "codex": CODEX_FIXTURE, "antigravity": AGY_FIXTURE})
        self.claude_login("user@example.com")
        report = self.run_json()
        self.assert_schema(report)
        self.assertEqual(report["claude"]["status"], "ok")
        self.assertEqual(report["agy"]["status"], "ok")
        self.assertEqual(report["codex"]["status"], "partial")

    def test_text_output_marks_unknown(self):
        self.fake_codexbar({"antigravity": AGY_FIXTURE})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(limit.main(["--color", "never"]), 0)
        text = out.getvalue()
        for title in ("CLAUDE", "CODEX / GPT", "AGY / ANTIGRAVITY", "Gemini weekly"):
            self.assertIn(title, text)
        self.assertIn("unused (window not started)", text)
        self.assertNotIn("\033[", text)

    def test_flags_preserved(self):
        self.fake_codexbar({})
        report = self.run_json("--color", "always", "--codex-account", "acct-1",
                               "--claude-observation", str(Path(self.tmp.name) / "none.json"))
        self.assert_schema(report)
        self.assertTrue(any("selected CodexBar account unavailable" in w
                            for w in report["codex"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
