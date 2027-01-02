import ast
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agents
import dashboard
import d200
from agents import AgentModule, AgentSession, claude


ROOT = Path(__file__).resolve().parents[1]


class AgentContracts(unittest.TestCase):
    def test_local_window_metadata_preserves_valid_measurements_independently(self):
        from datetime import datetime, timezone
        from agents.base import window, until
        expected_reset = datetime.fromtimestamp(1700000000, timezone.utc)
        for pct in (0, 100, 12.5, "47.25"):
            with self.subTest(pct=pct):
                result = window({"p": pct, "r": 1700000000}, "p", "r")
                self.assertEqual(result.used_percent, float(pct))
                self.assertEqual(result.resets_at, expected_reset)
        for pct in (float("nan"), float("inf"), -1, 101, True, [], {}, "bad", 10 ** 1000):
            with self.subTest(pct_type=type(pct).__name__):
                result = window({"p": pct, "r": 1700000000}, "p", "r")
                self.assertIsNone(result.used_percent)
                self.assertEqual(result.resets_at, expected_reset)
        result = window({"p": "12.5", "r": "2026-01-01T09:00:00+09:00"}, "p", "r")
        self.assertEqual(result.used_percent, 12.5)
        self.assertEqual(result.resets_at, datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(until(result.resets_at, datetime(2025, 12, 31, 23, tzinfo=timezone.utc)), "1h00m")

    def test_local_window_invalid_reset_does_not_break_known_percentage(self):
        from agents.base import window, until
        for reset in (float("nan"), float("inf"), 10 ** 1000, True, {}, [], "invalid",
                      "2026-01-01", "2026-01-01T09:00:00"):
            with self.subTest(reset_type=type(reset).__name__):
                result = window({"p": 42, "r": reset}, "p", "r")
                self.assertEqual(result.used_percent, 42.0)
                self.assertIsNone(result.resets_at)
                self.assertEqual(until(result.resets_at), "-")

    def test_registry_identity_and_keys(self):
        self.assertGreaterEqual(len(agents.MODULES), 2)
        self.assertEqual(len(agents.AGENTS), len(agents.MODULES))
        for module in agents.MODULES:
            with self.subTest(module=module.__name__):
                self.assertIsInstance(module, AgentModule)
                self.assertIs(agents.AGENTS[module.KEY], module)
                self.assertTrue(callable(module.sessions) and callable(module.usage))
                for name in ("KEY", "LABEL", "SHORT", "COLOR", "BG", "APP_TITLE"):
                    self.assertIsInstance(getattr(module, name), str)
                    self.assertTrue(getattr(module, name))

    def test_renderers_cannot_import_provider_implementations(self):
        providers = {module.__name__.split(".")[-1] for module in agents.MODULES}
        for name in ("dashboard.py", "panel.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports = {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    imports = {f"{node.module}.{alias.name}" for alias in node.names}
                else:
                    continue
                for module in providers:
                    prefix = f"agents.{module}"
                    self.assertFalse(any(path == prefix or path.startswith(prefix + ".")
                                         for path in imports), (name, node.lineno, prefix))

    def test_herdr_read_state_and_ack_do_not_mutate_provider_session(self):
        now = 2_000_000_000
        session = AgentSession("codex", "id", "project", now - 1)
        with patch("agents.time.time", return_value=now):
            with patch("agents._herdr.statuses", return_value={session.key: "idle"}):
                self.assertEqual(agents.merge_sessions([session]), [])
            with patch("agents._herdr.statuses", return_value={session.key: "unread"}):
                self.assertEqual(len(agents.merge_sessions([session])), 1)
                self.assertEqual(agents.merge_sessions([session], {session.key: now}), [])
            with patch("agents._herdr.statuses", return_value={session.key: "working"}):
                self.assertEqual(agents.merge_sessions([session])[0].state, "running")
        self.assertEqual(session.state, "done")
        self.assertFalse(session.seen)

    def test_deck_slots_cover_exactly_the_physical_buttons(self):
        self.assertEqual(dashboard.NEXT_BUTTON, dashboard.SESSIONS_PER_PAGE)
        self.assertEqual(
            (*range(dashboard.NEXT_BUTTON + 1), *dashboard.LIMIT_BUTTONS),
            tuple(range(d200.BUTTON_COUNT)),
        )
        self.assertEqual(dashboard.DYNAMIC_LIMIT_BUTTON, dashboard.LIMIT_BUTTONS[-1])


class ClaudeContracts(unittest.TestCase):
    def test_quota_provider_is_cached_for_at_least_120_seconds(self):
        with (
            patch.object(claude, "_live_cache", (0.0, None)),
            patch.object(claude, "_load_usage_cache", return_value=None),
            patch.object(claude, "_save_usage_cache"),
            patch.object(claude, "_token", return_value="test-token"),
            patch.object(claude, "http_json", return_value={}) as request,
            patch.object(claude.time, "time", return_value=1000) as clock,
        ):
            initial = claude.live()
            clock.return_value = 1119.999
            self.assertIs(claude.live(), initial)
            self.assertEqual(request.call_count, 1)

    def test_quota_error_does_not_log_secret_in_exception_payload(self):
        secret = "synthetic-credential-marker"
        output = io.StringIO()
        with (
            patch.object(claude, "_live_cache", (0.0, None)),
            patch.object(claude, "_load_usage_cache", return_value=None),
            patch.object(claude, "_token", return_value=secret),
            patch.object(claude, "http_json", side_effect=RuntimeError(secret)),
            redirect_stdout(output),
        ):
            self.assertIsNone(claude.live())
        self.assertIn("RuntimeError", output.getvalue())
        self.assertNotIn(secret, output.getvalue())


class HerdrCacheContracts(unittest.TestCase):
    def test_closed_terminal_details_are_removed_from_cache(self):
        from agents import herdr
        terminals = [{"address": "live", "agent": "codex", "status": "working"}]
        def hc(command, target):
            if command == "ls":
                return {"terminals": terminals}
            return {"foreground": {"pid": 123}, "labels": {}}
        with (
            patch.object(herdr, "_ls_cache", (0.0, [])),
            patch.object(herdr, "_get_cache", {"closed": (100.0, {})}),
            patch.object(herdr.time, "time", return_value=200.0),
            patch.object(herdr, "_hc", side_effect=hc),
        ):
            self.assertEqual(len(herdr._terminals()), 1)
            self.assertEqual(set(herdr._get_cache), {"live"})
