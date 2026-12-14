"""Tests for accounts.py - multi-account discovery and session attribution."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from accounts import (
    AccountResolver, attribute, discover_accounts, discover_projects_dirs,
)

# Two accounts: the default one is older, so it owns everything predating the second
ACCOUNT_A_CREATED = "2024-01-01T00:00:00.000000Z"
ACCOUNT_B_CREATED = "2026-07-07T00:00:00.000000Z"


def write_config(path, email, created_at):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "oauthAccount": {"emailAddress": email, "accountCreatedAt": created_at}
    }), encoding="utf-8")


def make_marker(config_dir, session_id, mtime=None):
    marker = config_dir / "session-env" / session_id
    marker.mkdir(parents=True, exist_ok=True)
    if mtime is not None:
        os.utime(marker, (mtime, mtime))
    return marker


class FakeHomeTestCase(unittest.TestCase):
    """Builds a throwaway home with two Claude config dirs."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.dir_a = self.home / ".claude"
        self.dir_b = self.home / ".claude-account2"
        # The default account keeps its real config one level up, at ~/.claude.json
        write_config(self.home / ".claude.json", "a@example.com", ACCOUNT_A_CREATED)
        (self.dir_a / "session-env").mkdir(parents=True)
        write_config(self.dir_b / ".claude.json", "b@example.com", ACCOUNT_B_CREATED)
        (self.dir_b / "session-env").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def accounts(self):
        return discover_accounts(home=self.home)


class TestDiscoverAccounts(FakeHomeTestCase):
    def test_finds_both_accounts(self):
        found = self.accounts()
        self.assertEqual([a["account"] for a in found], ["a@example.com", "b@example.com"])

    def test_sorted_oldest_first(self):
        found = self.accounts()
        self.assertLess(found[0]["created_at"], found[1]["created_at"])

    def test_reads_config_one_level_up_for_default_dir(self):
        # ~/.claude/.claude.json is a stub without credentials; the real
        # oauthAccount lives at ~/.claude.json and must win
        (self.dir_a / ".claude.json").write_text(json.dumps({"userID": "stub"}), encoding="utf-8")
        found = self.accounts()
        self.assertEqual(found[0]["account"], "a@example.com")

    def test_ignores_unrelated_directories(self):
        (self.home / "notclaude").mkdir()
        (self.home / ".claudia").mkdir()  # prefix-adjacent but not ".claude-"
        self.assertEqual(len(self.accounts()), 2)

    def test_falls_back_to_dir_name_without_credentials(self):
        anon = self.home / ".claude-anon"
        (anon / "session-env").mkdir(parents=True)
        names = [a["account"] for a in discover_accounts(home=self.home)]
        self.assertIn(".claude-anon", names)

    def test_skips_dir_with_neither_credentials_nor_markers(self):
        (self.home / ".claude-empty").mkdir()
        names = [a["account"] for a in discover_accounts(home=self.home)]
        self.assertNotIn(".claude-empty", names)

    def test_missing_home_returns_empty(self):
        self.assertEqual(discover_accounts(home=self.home / "nope"), [])


class TestDiscoverProjectsDirs(FakeHomeTestCase):
    def test_dedupes_symlinked_projects_dir(self):
        # The real-world case: account B symlinks its projects at account A's
        real = self.dir_a / "projects"
        real.mkdir()
        os.symlink(real, self.dir_b / "projects")
        dirs = discover_projects_dirs(self.accounts())
        self.assertEqual(len(dirs), 1)

    def test_keeps_genuinely_separate_dirs(self):
        (self.dir_a / "projects").mkdir()
        (self.dir_b / "projects").mkdir()
        self.assertEqual(len(discover_projects_dirs(self.accounts())), 2)

    def test_skips_missing_projects_dir(self):
        self.assertEqual(discover_projects_dirs(self.accounts()), [])


class TestAccountResolver(FakeHomeTestCase):
    def test_resolves_by_marker(self):
        make_marker(self.dir_b, "sess-b")
        resolver = AccountResolver(self.accounts())
        self.assertEqual(resolver.for_session("sess-b"), "b@example.com")

    def test_marker_beats_timestamp_rule(self):
        # Marker says account B even though the timestamp predates B's creation
        make_marker(self.dir_b, "sess-b")
        resolver = AccountResolver(self.accounts())
        self.assertEqual(
            resolver.for_session("sess-b", "2025-01-01T00:00:00Z"), "b@example.com"
        )

    def test_sole_account_rule_for_unmarked_old_session(self):
        resolver = AccountResolver(self.accounts())
        self.assertEqual(
            resolver.for_session("unmarked", "2025-06-01T00:00:00Z"), "a@example.com"
        )

    def test_unmarked_recent_session_is_unresolved(self):
        # Both accounts existed by then, so there's no honest answer
        resolver = AccountResolver(self.accounts())
        self.assertIsNone(resolver.for_session("unmarked", "2026-07-15T00:00:00Z"))

    def test_ambiguous_session_goes_to_earliest_marker(self):
        # A session resumed under the other account is claimed by whoever started it
        make_marker(self.dir_b, "shared", mtime=time.time() - 500)
        make_marker(self.dir_a, "shared", mtime=time.time())
        resolver = AccountResolver(self.accounts())
        self.assertEqual(resolver.for_session("shared"), "b@example.com")

    def test_ambiguous_tie_break_is_order_independent(self):
        make_marker(self.dir_a, "shared", mtime=time.time() - 500)
        make_marker(self.dir_b, "shared", mtime=time.time())
        resolver = AccountResolver(self.accounts())
        self.assertEqual(resolver.for_session("shared"), "a@example.com")

    def test_empty_session_id_is_unresolved(self):
        self.assertIsNone(AccountResolver(self.accounts()).for_session(""))

    def test_unparseable_timestamp_is_unresolved(self):
        resolver = AccountResolver(self.accounts())
        self.assertIsNone(resolver.for_session("unmarked", "not-a-date"))

    def test_no_accounts_resolves_nothing(self):
        self.assertIsNone(AccountResolver([]).for_session("anything"))


class TestAttribute(FakeHomeTestCase):
    def test_stamps_sessions_and_turns(self):
        make_marker(self.dir_b, "s1")
        resolver = AccountResolver(self.accounts())
        sessions = [{"session_id": "s1", "first_timestamp": "2026-07-10T00:00:00Z"}]
        turns = [{"session_id": "s1"}, {"session_id": "s1"}]

        new_sessions, new_turns = attribute(sessions, turns, resolver)

        self.assertEqual(new_sessions[0]["account"], "b@example.com")
        self.assertTrue(all(t["account"] == "b@example.com" for t in new_turns))

    def test_does_not_mutate_inputs(self):
        make_marker(self.dir_a, "s1")
        resolver = AccountResolver(self.accounts())
        sessions = [{"session_id": "s1", "first_timestamp": "2026-07-10T00:00:00Z"}]
        turns = [{"session_id": "s1"}]

        attribute(sessions, turns, resolver)

        self.assertNotIn("account", sessions[0])
        self.assertNotIn("account", turns[0])

    def test_unresolved_session_gets_none(self):
        resolver = AccountResolver(self.accounts())
        sessions = [{"session_id": "s1", "first_timestamp": "2026-07-15T00:00:00Z"}]
        new_sessions, new_turns = attribute(sessions, [{"session_id": "s1"}], resolver)
        self.assertIsNone(new_sessions[0]["account"])
        self.assertIsNone(new_turns[0]["account"])


if __name__ == "__main__":
    unittest.main()
