"""Tests for dashboard.py - API endpoint and data retrieval."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from scanner import get_db, init_db, upsert_sessions, insert_turns
from dashboard import (
    get_dashboard_data, DashboardHandler, HTML_TEMPLATE, run_scan, scan_status,
)

try:
    from http.server import HTTPServer
except ImportError:
    HTTPServer = None


class TestGetDashboardData(unittest.TestCase):
    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        # Insert sample data
        sessions = [{
            "session_id": "sess-abc123", "project_name": "user/myproject",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "main", "model": "claude-sonnet-4-6",
            "total_input_tokens": 5000, "total_output_tokens": 2000,
            "total_cache_read": 500, "total_cache_creation": 200,
            "turn_count": 10,
        }]
        upsert_sessions(conn, sessions)
        turns = [
            {
                "session_id": "sess-abc123", "timestamp": "2026-04-08T09:30:00Z",
                "model": "claude-sonnet-4-6", "input_tokens": 500,
                "output_tokens": 200, "cache_read_tokens": 50,
                "cache_creation_tokens": 20, "tool_name": None, "cwd": "/tmp",
            },
            {
                "session_id": "sess-abc123", "timestamp": "2026-04-08T14:15:00Z",
                "model": "claude-sonnet-4-6", "input_tokens": 300,
                "output_tokens": 150, "cache_read_tokens": 0,
                "cache_creation_tokens": 0, "tool_name": None, "cwd": "/tmp",
            },
        ]
        insert_turns(conn, turns)
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_returns_valid_structure(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("all_models", data)
        self.assertIn("daily_by_model", data)
        self.assertIn("sessions_all", data)
        self.assertIn("generated_at", data)

    def test_models_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("claude-sonnet-4-6", data["all_models"])

    def test_sessions_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertEqual(len(data["sessions_all"]), 1)
        session = data["sessions_all"][0]
        self.assertEqual(session["project"], "user/myproject")
        self.assertEqual(session["model"], "claude-sonnet-4-6")
        self.assertEqual(session["input"], 5000)

    def test_daily_by_model_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertGreater(len(data["daily_by_model"]), 0)
        day = data["daily_by_model"][0]
        self.assertIn("day", day)
        self.assertIn("model", day)
        self.assertIn("input", day)

    def test_missing_db_returns_error(self):
        data = get_dashboard_data(db_path=Path("/nonexistent/path/usage.db"))
        self.assertIn("error", data)

    def test_session_id_truncated(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        self.assertEqual(len(session["session_id"]), 8)

    def test_session_duration_calculated(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        # 1 hour = 60 minutes
        self.assertEqual(session["duration_min"], 60.0)

    def test_hourly_by_model_present(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("hourly_by_model", data)
        self.assertIsInstance(data["hourly_by_model"], list)

    def test_hourly_by_model_buckets_by_utc_hour(self):
        data = get_dashboard_data(db_path=self.db_path)
        rows = data["hourly_by_model"]
        # Two turns at UTC 09:30 and 14:15 → two hour buckets
        by_hour = {r["hour"]: r for r in rows}
        self.assertIn(9, by_hour)
        self.assertIn(14, by_hour)
        self.assertEqual(by_hour[9]["turns"], 1)
        self.assertEqual(by_hour[9]["output"], 200)
        self.assertEqual(by_hour[14]["turns"], 1)
        self.assertEqual(by_hour[14]["output"], 150)

    def test_hourly_by_model_carries_day_and_model(self):
        data = get_dashboard_data(db_path=self.db_path)
        rows = data["hourly_by_model"]
        self.assertTrue(all("day" in r and "model" in r for r in rows))
        self.assertTrue(all(r["model"] == "claude-sonnet-4-6" for r in rows))
        self.assertTrue(all(r["day"] == "2026-04-08" for r in rows))


class TestEmptyStringModelNormalization(unittest.TestCase):
    """Regression: turns with model='' (empty string) must group as 'unknown'.
    COALESCE(model, 'unknown') alone returns '' because empty string isn't NULL;
    NULLIF(model, '') is needed first."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "sess-empty", "project_name": "u/p",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T09:05:00Z",
            "git_branch": "", "model": "",
            "total_input_tokens": 100, "total_output_tokens": 50,
            "total_cache_read": 0, "total_cache_creation": 0,
            "turn_count": 1,
        }])
        insert_turns(conn, [{
            "session_id": "sess-empty", "timestamp": "2026-04-08T09:05:00Z",
            "model": "", "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "tool_name": None, "cwd": "/tmp",
        }])
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_all_models_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("unknown", data["all_models"])
        self.assertNotIn("", data["all_models"])

    def test_daily_by_model_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        models = {r["model"] for r in data["daily_by_model"]}
        self.assertIn("unknown", models)
        self.assertNotIn("", models)

    def test_hourly_by_model_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        models = {r["model"] for r in data["hourly_by_model"]}
        self.assertIn("unknown", models)
        self.assertNotIn("", models)


class TestMixedNullAndEmptyModel(unittest.TestCase):
    """Regression: a mix of model=NULL and model='' rows must collapse into a
    SINGLE 'unknown' group across all aggregations. Without `GROUP BY
    COALESCE(NULLIF(model, ''), 'unknown')` (matching the SELECT expression),
    SQLite groups by raw value and emits two distinct 'unknown' rows."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "sess-mix", "project_name": "u/p",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "", "model": "",
            "total_input_tokens": 200, "total_output_tokens": 100,
            "total_cache_read": 0, "total_cache_creation": 0,
            "turn_count": 2,
        }])
        # Insert one turn with model='' and one with model=NULL on the same day.
        # Use raw INSERT for the NULL row because insert_turns() requires the
        # model key to exist (would error on missing key, not on None).
        insert_turns(conn, [{
            "session_id": "sess-mix", "timestamp": "2026-04-08T09:00:00Z",
            "model": "", "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "tool_name": None, "cwd": "/tmp",
        }])
        conn.execute("""
            INSERT INTO turns (session_id, timestamp, model, input_tokens,
                output_tokens, cache_read_tokens, cache_creation_tokens,
                tool_name, cwd)
            VALUES ('sess-mix', '2026-04-08T09:30:00Z', NULL, 100, 50, 0, 0, NULL, '/tmp')
        """)
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_all_models_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        unknowns = [m for m in data["all_models"] if m == "unknown"]
        self.assertEqual(len(unknowns), 1, f"got duplicate 'unknown' rows: {data['all_models']}")

    def test_daily_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        unknown_rows = [r for r in data["daily_by_model"] if r["model"] == "unknown"]
        # One day, one model bucket
        self.assertEqual(len(unknown_rows), 1, f"got {unknown_rows}")
        self.assertEqual(unknown_rows[0]["turns"], 2)
        self.assertEqual(unknown_rows[0]["input"], 200)

    def test_hourly_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        # Both turns are in UTC hour 9 — must be one row, not two
        hour9 = [r for r in data["hourly_by_model"]
                 if r["hour"] == 9 and r["model"] == "unknown"]
        self.assertEqual(len(hour9), 1, f"got {hour9}")
        self.assertEqual(hour9[0]["turns"], 2)


class TestNonBillableModelFallback(unittest.TestCase):
    """Regression: when the user has only non-billable models (e.g. gemma, glm,
    local LLMs) — or all turns lack a model field — the default model selection
    must fall back to ALL models so the dashboard isn't blank."""

    def test_readurlmodels_fallback_in_html_template(self):
        # The fallback logic is JS; we assert the source contains the guard so
        # a future refactor doesn't silently remove it.
        self.assertIn("billable.length ? billable : allModels", HTML_TEMPLATE)


class TestDashboardHTTP(unittest.TestCase):
    """Integration test: start server and make HTTP requests."""

    @classmethod
    def setUpClass(cls):
        # Redirect DB_PATH + projects dirs to a tempdir so /api/rescan
        # doesn't unlink the user's real ~/.claude/usage.db or scan their
        # real transcript directory during tests.
        import dashboard as _d
        import scanner as _s
        cls._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmpdir.name)
        tmp_projects = tmp / "projects"
        tmp_projects.mkdir()
        cls._patches = {
            (_d, "DB_PATH"):                (_d.DB_PATH,                tmp / "usage.db"),
            (_s, "DB_PATH"):                (_s.DB_PATH,                tmp / "usage.db"),
            (_s, "PROJECTS_DIR"):           (_s.PROJECTS_DIR,           tmp_projects),
            (_s, "DEFAULT_PROJECTS_DIRS"):  (_s.DEFAULT_PROJECTS_DIRS,  [tmp_projects]),
        }
        for (mod, name), (_orig, new) in cls._patches.items():
            setattr(mod, name, new)

        cls.server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        for (mod, name), (orig, _new) in cls._patches.items():
            setattr(mod, name, orig)
        cls._tmpdir.cleanup()

    def test_index_returns_html(self):
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers["Content-Type"])

    def test_index_with_query_string_returns_html(self):
        # Regression: ?range=... and ?models=... must not 404. The dashboard
        # itself rewrites the URL with these params via history.replaceState,
        # so anything that reloads or bookmarks the page hits this path.
        for qs in ("?range=all", "?range=30d&models=claude-opus-4-7"):
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/{qs}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"Claude Code Usage", resp.read())

    def test_api_data_with_query_string(self):
        # /api/data is fetched without query parameters today, but the route
        # should be tolerant if any are tacked on (e.g. cache-busting).
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/data?_=cachebust"
        ) as resp:
            self.assertEqual(resp.status, 200)

    def test_api_data_returns_json(self):
        url = f"http://127.0.0.1:{self.port}/api/data"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers["Content-Type"])
            data = json.loads(resp.read())
            # Should have expected keys (or error if no DB)
            self.assertTrue("all_models" in data or "error" in data)

    def test_api_rescan_returns_json(self):
        url = f"http://127.0.0.1:{self.port}/api/rescan"
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers["Content-Type"])
            data = json.loads(resp.read())
            self.assertIn("new", data)
            self.assertIn("updated", data)
            self.assertIn("skipped", data)

    def test_api_rescan_reports_it_did_not_rebuild(self):
        url = f"http://127.0.0.1:{self.port}/api/rescan"
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            self.assertFalse(data["rebuilt"])
            self.assertIsNone(data["backup"])
            self.assertEqual(data["turns_lost"], 0)

    def test_api_scan_status_returns_counts(self):
        url = f"http://127.0.0.1:{self.port}/api/scan-status"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
            for key in ("sessions", "turns", "source_files", "missing_source_files"):
                self.assertIn(key, data)

    def test_api_rebuild_returns_json(self):
        url = f"http://127.0.0.1:{self.port}/api/rebuild"
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read())
            self.assertTrue(data["rebuilt"])

    def test_post_to_unknown_path_is_404(self):
        url = f"http://127.0.0.1:{self.port}/api/nope"
        req = urllib.request.Request(url, method="POST")
        try:
            urllib.request.urlopen(req)
            self.fail("Expected 404")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 404)

    def test_404_for_unknown_path(self):
        url = f"http://127.0.0.1:{self.port}/nonexistent"
        try:
            urllib.request.urlopen(url)
            self.fail("Expected 404")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 404)


class TestHTMLTemplate(unittest.TestCase):
    def test_template_is_valid_html(self):
        self.assertIn("<!DOCTYPE html>", HTML_TEMPLATE)
        self.assertIn("</html>", HTML_TEMPLATE)

    def test_template_has_esc_function(self):
        """Verify XSS protection is present (PR #10)."""
        self.assertIn("function esc(", HTML_TEMPLATE)

    def test_template_has_chart_js(self):
        self.assertIn("chart.js", HTML_TEMPLATE.lower())

    def test_template_has_substring_matching(self):
        """Verify getPricing falls back to substring match for unknown models."""
        self.assertIn("m.includes('opus')", HTML_TEMPLATE)
        self.assertIn("m.includes('sonnet')", HTML_TEMPLATE)
        self.assertIn("m.includes('haiku')", HTML_TEMPLATE)

    def test_unknown_models_return_null(self):
        """Verify getPricing returns null for non-Anthropic models."""
        self.assertIn("return null;", HTML_TEMPLATE)

    def test_hourly_chart_canvas_present(self):
        """Hourly distribution chart has a canvas + TZ toggle."""
        self.assertIn('id="chart-hourly"', HTML_TEMPLATE)
        self.assertIn('data-tz="local"', HTML_TEMPLATE)
        self.assertIn('data-tz="utc"', HTML_TEMPLATE)

    def test_hourly_peak_hour_constants(self):
        """Peak-hour set covers UTC 12–17 (Mon–Fri 05:00–11:00 PT)."""
        self.assertIn('PEAK_HOURS_UTC', HTML_TEMPLATE)
        self.assertIn('[12, 13, 14, 15, 16, 17]', HTML_TEMPLATE)

    def test_today_range_button_present(self):
        """The 'Today' range button is wired into RANGE_LABELS, RANGE_TICKS,
        getRangeBounds, and the filter-bar HTML."""
        self.assertIn("data-range=\"today\"", HTML_TEMPLATE)
        self.assertIn("'today': 'Today'", HTML_TEMPLATE)
        self.assertIn("'today': 1", HTML_TEMPLATE)
        # Bounds case: today returns start === end === today's ISO date
        self.assertIn("range === 'today'", HTML_TEMPLATE)


class TestPricingParity(unittest.TestCase):
    """Verify CLI and dashboard pricing tables stay in sync."""

    def _extract_js_pricing(self):
        """Extract pricing values from the dashboard JS PRICING object."""
        import re
        prices = {}
        for match in re.finditer(
            r"'(claude-[^']+)':\s*\{\s*input:\s*([\d.]+),\s*output:\s*([\d.]+)",
            HTML_TEMPLATE
        ):
            model, inp, out = match.group(1), float(match.group(2)), float(match.group(3))
            prices[model] = {"input": inp, "output": out}
        return prices

    def test_all_cli_models_in_dashboard(self):
        from cli import PRICING as CLI_PRICING
        js_prices = self._extract_js_pricing()
        for model in CLI_PRICING:
            self.assertIn(model, js_prices, f"{model} missing from dashboard JS")

    def test_prices_match(self):
        from cli import PRICING as CLI_PRICING
        js_prices = self._extract_js_pricing()
        for model in CLI_PRICING:
            self.assertAlmostEqual(
                CLI_PRICING[model]["input"], js_prices[model]["input"],
                msg=f"{model} input price mismatch"
            )
            self.assertAlmostEqual(
                CLI_PRICING[model]["output"], js_prices[model]["output"],
                msg=f"{model} output price mismatch"
            )


class TestRescanPreservesHistory(unittest.TestCase):
    """Rescan is incremental; rebuild is destructive but backed up.

    Claude Code prunes old JSONL transcripts, so the DB holds history whose
    source files are gone. These tests model that: a row in the DB that no
    scan can reconstruct.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "usage.db"
        self.projects = self.tmp / "projects"
        self.projects.mkdir()

        import scanner as _s
        self._orig_dirs = _s.DEFAULT_PROJECTS_DIRS
        _s.DEFAULT_PROJECTS_DIRS = [self.projects]

        # A session whose transcript no longer exists on disk
        conn = get_db(self.db_path)
        init_db(conn)
        conn.execute(
            "INSERT INTO sessions (session_id, project_name, first_timestamp, "
            "last_timestamp, model, turn_count) VALUES (?,?,?,?,?,?)",
            ("pruned", "u/p", "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z",
             "claude-opus-4-8", 1),
        )
        conn.execute(
            "INSERT INTO turns (session_id, timestamp, model, input_tokens, "
            "output_tokens, message_id) VALUES (?,?,?,?,?,?)",
            ("pruned", "2026-01-01T00:30:00Z", "claude-opus-4-8", 10, 20, "gone-1"),
        )
        conn.execute(
            "INSERT INTO processed_files (path, mtime, lines) VALUES (?,?,?)",
            (str(self.projects / "deleted.jsonl"), 1.0, 5),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        import scanner as _s
        _s.DEFAULT_PROJECTS_DIRS = self._orig_dirs
        self._tmp.cleanup()

    def turn_count(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        finally:
            conn.close()

    def test_rescan_keeps_history_with_no_source_file(self):
        result = run_scan(db_path=self.db_path, rebuild=False)
        self.assertEqual(self.turn_count(), 1)
        self.assertEqual(result["turns_lost"], 0)
        self.assertFalse(result["rebuilt"])
        self.assertIsNone(result["backup"])

    def test_rebuild_drops_unreconstructable_history(self):
        result = run_scan(db_path=self.db_path, rebuild=True)
        self.assertEqual(self.turn_count(), 0)
        self.assertEqual(result["turns_lost"], 1)
        self.assertTrue(result["rebuilt"])

    def test_rebuild_backup_is_restorable(self):
        result = run_scan(db_path=self.db_path, rebuild=True)
        backup = Path(result["backup"])
        self.assertTrue(backup.exists())
        conn = sqlite3.connect(backup)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        finally:
            conn.close()

    def test_second_rebuild_does_not_clobber_first_backup(self):
        first = Path(run_scan(db_path=self.db_path, rebuild=True)["backup"])
        second = run_scan(db_path=self.db_path, rebuild=True)["backup"]
        # The first backup still holds the pre-loss data
        self.assertNotEqual(str(first), str(second))
        conn = sqlite3.connect(first)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        finally:
            conn.close()

    def test_scan_status_counts_missing_sources(self):
        status = scan_status(self.db_path)
        self.assertEqual(status["turns"], 1)
        self.assertEqual(status["sessions"], 1)
        self.assertEqual(status["source_files"], 1)
        self.assertEqual(status["missing_source_files"], 1)

    def test_scan_status_on_missing_db_is_zeroed(self):
        status = scan_status(self.tmp / "nope.db")
        self.assertEqual(status["turns"], 0)
        self.assertEqual(status["missing_source_files"], 0)

    def test_rebuild_on_missing_db_takes_no_backup(self):
        result = run_scan(db_path=self.tmp / "fresh.db", rebuild=True)
        self.assertIsNone(result["backup"])
        self.assertEqual(result["turns_lost"], 0)


class TestAccountsInDashboardData(unittest.TestCase):
    """The account dimension, including databases predating it."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)

    def tearDown(self):
        os.unlink(self.tmpfile.name)

    def seed(self, accounts):
        """One session + turn per account name given."""
        conn = get_db(self.db_path)
        init_db(conn)
        for i, account in enumerate(accounts):
            conn.execute(
                "INSERT INTO sessions (session_id, project_name, first_timestamp, "
                "last_timestamp, model, turn_count, account) VALUES (?,?,?,?,?,?,?)",
                ("s%d" % i, "u/p", "2026-07-10T00:00:00Z", "2026-07-10T01:00:00Z",
                 "claude-opus-4-8", 1, account),
            )
            conn.execute(
                "INSERT INTO turns (session_id, timestamp, model, input_tokens, "
                "output_tokens, message_id, account) VALUES (?,?,?,?,?,?,?)",
                ("s%d" % i, "2026-07-10T00:30:00Z", "claude-opus-4-8", 10, 20,
                 "m%d" % i, account),
            )
        conn.commit()
        conn.close()

    def test_lists_distinct_accounts_with_short_labels(self):
        self.seed(["a@example.com", "b@example.com"])
        data = get_dashboard_data(self.db_path)
        self.assertEqual(
            sorted(a["account"] for a in data["all_accounts"]),
            ["a@example.com", "b@example.com"],
        )
        self.assertEqual(sorted(a["label"] for a in data["all_accounts"]), ["a", "b"])

    def test_unattributed_rows_get_no_account_button(self):
        self.seed(["a@example.com", None])
        data = get_dashboard_data(self.db_path)
        self.assertEqual([a["account"] for a in data["all_accounts"]], ["a@example.com"])
        # ...but the row is still present, so the combined view keeps it
        self.assertEqual(len(data["sessions_all"]), 2)
        self.assertIn("", [s["account"] for s in data["sessions_all"]])

    def test_account_present_on_every_record_type(self):
        self.seed(["a@example.com"])
        data = get_dashboard_data(self.db_path)
        for key in ("daily_by_model", "hourly_by_model", "sessions_all"):
            self.assertTrue(data[key], "%s should not be empty" % key)
            self.assertEqual(data[key][0]["account"], "a@example.com")

    def test_legacy_db_without_account_column_still_works(self):
        # A user upgrading opens the dashboard before running a fresh scan
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY, project_name TEXT,
                first_timestamp TEXT, last_timestamp TEXT, git_branch TEXT,
                total_input_tokens INTEGER DEFAULT 0, total_output_tokens INTEGER DEFAULT 0,
                total_cache_read INTEGER DEFAULT 0, total_cache_creation INTEGER DEFAULT 0,
                model TEXT, turn_count INTEGER DEFAULT 0);
            CREATE TABLE turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, timestamp TEXT,
                model TEXT, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0, cache_creation_tokens INTEGER DEFAULT 0,
                tool_name TEXT, cwd TEXT, message_id TEXT);
            INSERT INTO sessions (session_id, project_name, first_timestamp,
                last_timestamp, model, turn_count)
                VALUES ('s0','u/p','2026-07-10T00:00:00Z','2026-07-10T01:00:00Z','claude-opus-4-8',1);
            INSERT INTO turns (session_id, timestamp, model, input_tokens, output_tokens, message_id)
                VALUES ('s0','2026-07-10T00:30:00Z','claude-opus-4-8',10,20,'m0');
        """)
        conn.commit()
        conn.close()

        data = get_dashboard_data(self.db_path)

        self.assertNotIn("error", data)
        self.assertEqual(data["all_accounts"], [])
        self.assertEqual(data["sessions_all"][0]["account"], "")
        self.assertEqual(data["daily_by_model"][0]["account"], "")


if __name__ == "__main__":
    unittest.main()
