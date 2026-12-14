"""
accounts.py - Discovers local Claude Code accounts and attributes sessions to them.

Claude Code supports running several accounts on one machine by pointing
CLAUDE_CONFIG_DIR at different directories (~/.claude, ~/.claude-account2, ...).
The transcripts themselves carry no account identity — a JSONL record only knows
its `sessionId`. What *is* per-account is the `session-env/<sessionId>/` marker
directory each config dir keeps.

So attribution works backwards from those markers:

    1. marker lookup   — sessionId present in exactly one account's session-env
    2. sole-account    — no marker, but only one account existed at that time
    3. unresolved      — returns None (shown only in the combined view)

A session can appear in two marker dirs if it was resumed under the other
account; the earliest marker wins (whoever started it).

Markers are an undocumented Claude Code internal and get pruned periodically
(see `.last-cleanup` in each config dir), so the scanner snapshots whatever it
resolves into the DB. Once stored, attribution survives the marker's deletion.
"""

import json
import os
from datetime import datetime
from pathlib import Path

# Config dirs are ~/.claude plus any sibling ~/.claude-<name>
CONFIG_DIR_PREFIX = ".claude"

# The default account keeps its config at ~/.claude.json (outside the config
# dir); alternate dirs keep it at <dir>/.claude.json. Try both, in that order.
CONFIG_FILE_NAME = ".claude.json"


def _parse_iso(value):
    """Parse an ISO-8601 timestamp to epoch seconds. Returns None if unparseable."""
    if not value or not isinstance(value, str):
        return None
    try:
        # Python 3.8's fromisoformat rejects a trailing 'Z'
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _read_config(config_dir):
    """Return the parsed .claude.json for a config dir, or {} if unreadable.

    The default ~/.claude has a config file in *both* places: a small stub at
    ~/.claude/.claude.json and the real one, holding `oauthAccount`, at
    ~/.claude.json. So prefer whichever candidate actually carries credentials
    rather than simply taking the first that parses.
    """
    candidates = [config_dir / CONFIG_FILE_NAME]
    # The default ~/.claude historically stores its config one level up
    if config_dir.name == CONFIG_DIR_PREFIX:
        candidates.append(config_dir.parent / CONFIG_FILE_NAME)

    fallback = {}
    for path in candidates:
        try:
            with path.open(encoding="utf-8") as fh:
                config = json.load(fh)
        except (OSError, ValueError):
            continue
        if config.get("oauthAccount"):
            return config
        if not fallback:
            fallback = config
    return fallback


def discover_accounts(home=None):
    """Find every Claude Code config dir on this machine.

    Returns a list of dicts sorted by created_at (oldest first):
        {account, email, config_dir, projects_dir, session_env_dir, created_at}

    `account` is the stable identifier written to the DB — the account email
    when available, otherwise the config dir name.
    """
    home = Path(home) if home else Path.home()
    if not home.is_dir():
        return []

    found = []
    try:
        entries = sorted(home.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.is_dir():
            continue
        name = entry.name
        if name != CONFIG_DIR_PREFIX and not name.startswith(CONFIG_DIR_PREFIX + "-"):
            continue

        config = _read_config(entry)
        oauth = config.get("oauthAccount") or {}
        email = oauth.get("emailAddress") or ""

        # A directory with neither credentials nor session markers isn't an account
        session_env = entry / "session-env"
        if not email and not session_env.is_dir():
            continue

        found.append({
            "account": email or name,
            "email": email,
            "config_dir": entry,
            "projects_dir": entry / "projects",
            "session_env_dir": session_env,
            "created_at": _parse_iso(oauth.get("accountCreatedAt")),
        })

    # Oldest first, so the sole-account rule reads naturally
    return sorted(found, key=lambda a: (a["created_at"] is None, a["created_at"] or 0))


def discover_projects_dirs(accounts):
    """Transcript dirs across all accounts, deduped by real path.

    Accounts commonly symlink `projects` at a shared tree, so two accounts can
    resolve to one directory — scanning it twice would double-count.
    """
    seen = set()
    dirs = []
    for acct in accounts:
        path = acct["projects_dir"]
        if not path.is_dir():
            continue
        try:
            real = path.resolve()
        except OSError:
            real = path
        if real in seen:
            continue
        seen.add(real)
        dirs.append(path)
    return dirs


class AccountResolver:
    """Maps session IDs to accounts. Built once per scan, then read-only."""

    def __init__(self, accounts):
        self.accounts = list(accounts)
        self._markers = self._index_markers(self.accounts)

    @staticmethod
    def _index_markers(accounts):
        """session_id -> account name, earliest marker winning ties."""
        claims = {}
        for acct in accounts:
            directory = acct["session_env_dir"]
            if not directory.is_dir():
                continue
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                existing = claims.get(entry.name)
                if existing is None or mtime < existing[0]:
                    claims[entry.name] = (mtime, acct["account"])
        return {sid: claim[1] for sid, claim in claims.items()}

    def _sole_account_at(self, timestamp):
        """The only account that existed at `timestamp`, if there was just one."""
        epoch = _parse_iso(timestamp)
        if epoch is None:
            return None
        existing = [
            a["account"] for a in self.accounts
            if a["created_at"] is not None and a["created_at"] <= epoch
        ]
        return existing[0] if len(existing) == 1 else None

    def for_session(self, session_id, first_timestamp=None):
        """Resolve one session to an account name, or None if unattributable."""
        if not session_id:
            return None
        marker = self._markers.get(session_id)
        if marker:
            return marker
        return self._sole_account_at(first_timestamp)


def attribute(sessions, turns, resolver):
    """Stamp Claude sessions and turns with their account. Returns new lists.

    Only Claude Code rows are attributed: Codex sessions have no session-env
    marker, and the sole-account rule would wrongly hand them to a Claude
    account, so they stay None.
    """
    def key(row):
        return (row.get("source", "claude"), row["session_id"])

    by_session = {
        key(s): (resolver.for_session(s["session_id"], s.get("first_timestamp"))
                 if s.get("source", "claude") == "claude" else None)
        for s in sessions
    }
    stamped_sessions = [{**s, "account": by_session.get(key(s))} for s in sessions]
    stamped_turns = [{**t, "account": by_session.get(key(t))} for t in turns]
    return stamped_sessions, stamped_turns
