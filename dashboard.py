"""
dashboard.py - Local web dashboard served on localhost:8080.
"""

import json
import os
import shutil
import sqlite3
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime

DB_PATH = Path.home() / ".claude" / "usage.db"


def _db_counts(db_path):
    """(sessions, turns) currently stored. Zeros if there's no readable DB."""
    if not Path(db_path).exists():
        return (0, 0)
    try:
        conn = sqlite3.connect(db_path)
        try:
            sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            turns = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            return (sessions, turns)
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return (0, 0)


def _source_file_status(db_path):
    """(total, missing) transcript files this DB was built from.

    Claude Code prunes old JSONL transcripts, so the DB routinely holds history
    whose source files are gone. `missing` is exactly the history a from-scratch
    rebuild cannot reconstruct.
    """
    if not Path(db_path).exists():
        return (0, 0)
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT path FROM processed_files").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return (0, 0)
    missing = sum(1 for (path,) in rows if not os.path.exists(path))
    return (len(rows), missing)


def scan_status(db_path=None):
    """What a rebuild would cost, for the confirmation prompt."""
    db_path = Path(db_path) if db_path else DB_PATH
    sessions, turns = _db_counts(db_path)
    total_files, missing_files = _source_file_status(db_path)
    return {
        "sessions": sessions,
        "turns": turns,
        "source_files": total_files,
        "missing_source_files": missing_files,
    }


def _backup_db(db_path):
    """Copy the DB aside before a destructive rebuild. Returns the backup path.

    Timestamped rather than a single `.bak`, so a second rebuild can't overwrite
    a good backup with an already-truncated one.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = db_path.name + "." + stamp
    backup = db_path.with_name(base + ".bak")
    # Two rebuilds inside the same second would otherwise collide, and the
    # second would overwrite a good backup with an already-truncated DB
    suffix = 2
    while backup.exists():
        backup = db_path.with_name("%s-%d.bak" % (base, suffix))
        suffix += 1
    shutil.copy2(str(db_path), str(backup))
    return backup


def run_scan(db_path=None, rebuild=False):
    """Scan transcripts into the DB.

    Incremental by default — existing rows are preserved and `scan()` fills in
    anything new, which is what "my data looks stale" actually calls for.

    `rebuild=True` is the destructive path: it backs the DB up, deletes it, and
    reconstructs purely from the transcripts still on disk. Anything sourced
    from a since-pruned file is lost, hence the backup.

    DB_PATH / DEFAULT_PROJECTS_DIRS are passed explicitly because scan()'s
    default arguments are frozen at def time and would ignore patched globals.
    """
    import scanner

    db_path = Path(db_path) if db_path else DB_PATH
    before_sessions, before_turns = _db_counts(db_path)

    backup = None
    if rebuild and db_path.exists():
        backup = _backup_db(db_path)
        db_path.unlink()

    result = scanner.scan(
        db_path=db_path,
        projects_dirs=scanner.DEFAULT_PROJECTS_DIRS,
        verbose=False,
    )

    after_sessions, after_turns = _db_counts(db_path)
    return {
        **result,
        "rebuilt": bool(rebuild),
        "backup": str(backup) if backup else None,
        "turns_before": before_turns,
        "turns_after": after_turns,
        # Positive only after a rebuild that couldn't reconstruct pruned history
        "turns_lost": max(0, before_turns - after_turns),
        "sessions_lost": max(0, before_sessions - after_sessions),
    }


def _has_column(conn, table, column):
    """True if `table` has `column`. Used to stay compatible with a DB written
    before the account column existed — the dashboard is often opened against
    an old database before the user has run a fresh scan."""
    try:
        rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    except sqlite3.DatabaseError:
        return False
    return any(r["name"] == column for r in rows)


def get_dashboard_data(db_path=DB_PATH):
    if not db_path.exists():
        return {"error": "Database not found. Run: python cli.py scan"}

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Pre-account databases have no such column; fall back to a constant so
    # every row reads as unattributed and the switcher simply stays hidden.
    turns_account = "COALESCE(account, '')" if _has_column(conn, "turns", "account") else "''"
    sessions_account = "COALESCE(account, '')" if _has_column(conn, "sessions", "account") else "''"

    # ── All models (for filter UI) ────────────────────────────────────────────
    # GROUP BY uses the normalised expression too so NULL and '' don't end up
    # as two separate "unknown" rows.
    model_rows = conn.execute("""
        SELECT COALESCE(NULLIF(model, ''), 'unknown') as model
        FROM turns
        GROUP BY COALESCE(NULLIF(model, ''), 'unknown')
        ORDER BY SUM(input_tokens + output_tokens) DESC
    """).fetchall()
    all_models = [r["model"] for r in model_rows]

    # ── Accounts present in the data (for the account switcher) ───────────────
    # `account` is NULL for sessions the scanner couldn't attribute; those are
    # reachable only from the combined view, so they get no button of their own.
    account_rows = conn.execute("""
        SELECT %s as account, SUM(input_tokens + output_tokens) as tokens
        FROM turns
        GROUP BY %s
        HAVING account != ''
        ORDER BY tokens DESC
    """ % (turns_account, turns_account)).fetchall()
    all_accounts = [{
        "account": r["account"],
        # Emails make for wide buttons — show the local part, full value on hover
        "label":   r["account"].split("@")[0] if "@" in r["account"] else r["account"],
    } for r in account_rows]

    # ── Daily per-model, ALL history (client filters by range) ────────────────
    daily_rows = conn.execute("""
        SELECT
            substr(timestamp, 1, 10)   as day,
            COALESCE(NULLIF(model, ''), 'unknown') as model,
            %s                         as account,
            SUM(input_tokens)          as input,
            SUM(output_tokens)         as output,
            SUM(cache_read_tokens)     as cache_read,
            SUM(cache_creation_tokens) as cache_creation,
            COUNT(*)                   as turns
        FROM turns
        GROUP BY day, COALESCE(NULLIF(model, ''), 'unknown'), %s
        ORDER BY day, model
    """ % (turns_account, turns_account)).fetchall()

    daily_by_model = [{
        "day":            r["day"],
        "model":          r["model"],
        "account":        r["account"],
        "input":          r["input"] or 0,
        "output":         r["output"] or 0,
        "cache_read":     r["cache_read"] or 0,
        "cache_creation": r["cache_creation"] or 0,
        "turns":          r["turns"] or 0,
    } for r in daily_rows]

    # ── Hourly per-day per-model (client filters by range + TZ-shifts) ────────
    # Timestamps are ISO8601 UTC (e.g. "2026-04-08T09:30:00Z"); chars 12-13 = hour.
    hourly_rows = conn.execute("""
        SELECT
            substr(timestamp, 1, 10)                  as day,
            CAST(substr(timestamp, 12, 2) AS INTEGER) as hour,
            COALESCE(NULLIF(model, ''), 'unknown')    as model,
            %s                                        as account,
            SUM(output_tokens)                        as output,
            COUNT(*)                                  as turns
        FROM turns
        WHERE timestamp IS NOT NULL AND length(timestamp) >= 13
        GROUP BY day, hour, COALESCE(NULLIF(model, ''), 'unknown'), %s
        ORDER BY day, hour, model
    """ % (turns_account, turns_account)).fetchall()

    hourly_by_model = [{
        "day":     r["day"],
        "hour":    r["hour"] if r["hour"] is not None else 0,
        "model":   r["model"],
        "account": r["account"],
        "output":  r["output"] or 0,
        "turns":   r["turns"] or 0,
    } for r in hourly_rows]

    # ── All sessions (client filters by range and model) ──────────────────────
    session_rows = conn.execute("""
        SELECT
            session_id, project_name, first_timestamp, last_timestamp,
            total_input_tokens, total_output_tokens,
            total_cache_read, total_cache_creation, model, turn_count,
            git_branch, %s as account
        FROM sessions
        ORDER BY last_timestamp DESC
    """ % sessions_account).fetchall()

    sessions_all = []
    for r in session_rows:
        try:
            t1 = datetime.fromisoformat(r["first_timestamp"].replace("Z", "+00:00"))
            t2 = datetime.fromisoformat(r["last_timestamp"].replace("Z", "+00:00"))
            duration_min = round((t2 - t1).total_seconds() / 60, 1)
        except Exception:
            duration_min = 0
        sessions_all.append({
            "session_id":    r["session_id"][:8],
            "project":       r["project_name"] or "unknown",
            "branch":        r["git_branch"] or "",
            "account":       r["account"] or "",
            "last":          (r["last_timestamp"] or "")[:16].replace("T", " "),
            "last_date":     (r["last_timestamp"] or "")[:10],
            "duration_min":  duration_min,
            "model":         r["model"] or "unknown",
            "turns":         r["turn_count"] or 0,
            "input":         r["total_input_tokens"] or 0,
            "output":        r["total_output_tokens"] or 0,
            "cache_read":    r["total_cache_read"] or 0,
            "cache_creation": r["total_cache_creation"] or 0,
        })

    conn.close()

    return {
        "all_models":      all_models,
        "all_accounts":    all_accounts,
        "daily_by_model":  daily_by_model,
        "hourly_by_model": hourly_by_model,
        "sessions_all":    sessions_all,
        "generated_at":    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Claude Code Usage Dashboard</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
  :root {
    --bg: #161617;      /* page base */
    --card: #1E1F20;    /* raised one step above the page */
    --border: #2C2D2E;
    --text: #BFBFBF;
    --muted: #4F4F50;
    --accent: #d97757;
    --blue: #48A0C7;
    --green: #74C991;
    --red: #C74E39;
    --raised: #2E2F31;  /* hover / raised surfaces — top of the elevation ladder */
    --selected: #262626;  /* selected chips / tabs (neutral, not accent) */
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; font-size: 14px; }

  /* VS Code-style scrollbars. The dashboard renders inside a webview iframe,
     which doesn't inherit VS Code's --vscode-* theme variables, so we set the
     scrollbar here: no arrows, grey thumb (#28292B, #8B8B8D on hover) over a
     #121314 track, in a 21px gutter. Also fits the dark UI standalone. */
  * { scrollbar-width: auto; scrollbar-color: #28292B #121314; }
  ::-webkit-scrollbar { width: 21px; height: 21px; }
  ::-webkit-scrollbar-track { background: #121314; }
  ::-webkit-scrollbar-thumb { background-color: #28292B; border: 3px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-thumb:hover { background-color: #8B8B8D; }
  ::-webkit-scrollbar-thumb:active { background-color: #8B8B8D; }
  ::-webkit-scrollbar-corner { background: #121314; }

  header { background: var(--card); border-bottom: 1px solid var(--border); padding: 16px 24px; display: flex; align-items: center; justify-content: space-between; }
  header h1 { font-size: 18px; font-weight: 600; color: var(--text); }
  header .header-title { display: flex; align-items: center; gap: 10px; }
  /* The icon is a monochrome silhouette (white shape on transparent). We paint
     it with the title color via a CSS mask + background-color, so it matches
     `header h1` — the lightest text color. */
  header .header-icon {
    width: 26px; height: 26px; flex-shrink: 0; display: block;
    background-color: var(--text);
    -webkit-mask: url("icon.svg") no-repeat center / contain;
    mask: url("icon.svg") no-repeat center / contain;
  }
  header .meta { color: var(--muted); font-size: 12px; text-align: right; line-height: 1.5; margin-right: 20px; }
  #rescan-btn, #rebuild-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 4px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; margin-top: 4px; }
  #rescan-btn:hover { color: var(--text); border-color: var(--accent); }
  #rescan-btn:disabled, #rebuild-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  /* Destructive: reads as secondary until hovered, then warns in red */
  #rebuild-btn { opacity: 0.65; }
  #rebuild-btn:hover { color: var(--red); border-color: var(--red); opacity: 1; }
  .header-actions { display: flex; gap: 6px; align-items: flex-start; }

  #filter-bar { background: var(--card); border-bottom: 1px solid var(--border); padding: 10px 24px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .filter-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); white-space: nowrap; }
  .filter-sep { width: 1px; height: 22px; background: var(--border); flex-shrink: 0; }
  /* display:contents so the account controls sit in #filter-bar's flex flow
     directly; the [hidden] rule is more specific so it still wins. */
  #account-filter { display: contents; }
  #account-filter[hidden] { display: none; }
  #model-checkboxes { display: flex; flex-wrap: wrap; gap: 6px; }
  .model-cb-label { display: flex; align-items: center; gap: 5px; padding: 3px 10px; border-radius: 20px; border: 1px solid var(--border); cursor: pointer; font-size: 12px; color: var(--muted); transition: border-color 0.15s, color 0.15s, background 0.15s; user-select: none; }
  .model-cb-label:hover { border-color: var(--accent); color: var(--text); }
  .model-cb-label.checked { background: var(--selected); border-color: var(--accent); color: var(--text); }
  .model-cb-label input { display: none; }
  .filter-btn { padding: 3px 10px; border-radius: 4px; border: 1px solid var(--border); background: transparent; color: var(--muted); font-size: 11px; cursor: pointer; white-space: nowrap; }
  .filter-btn:hover { border-color: var(--accent); color: var(--text); }
  .range-group { display: flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; flex-shrink: 0; }
  .range-btn { padding: 4px 13px; background: transparent; border: none; border-right: 1px solid var(--border); color: var(--muted); font-size: 12px; cursor: pointer; transition: background 0.15s, color 0.15s; }
  .range-btn:last-child { border-right: none; }
  .range-btn:hover { background: var(--raised); color: var(--text); }
  .range-btn.active { background: var(--selected); color: var(--text); font-weight: 600; }

  .container { max-width: 1400px; margin: 0 auto; padding: 24px; }
  .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 16px; margin-bottom: 24px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }
  .stat-card .label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }
  .stat-card .value { font-size: 22px; font-weight: 700; }
  .stat-card .sub { color: var(--muted); font-size: 11px; margin-top: 4px; }

  .charts-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 24px; }
  /* min-width:0 lets the grid column shrink below the canvas's intrinsic
     pixel width; without it, narrowing the window can't narrow the container,
     so Chart.js's ResizeObserver never fires until a data refresh rebuilds the
     canvas. (Expanding already works — 1fr columns grow freely.) */
  .chart-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 20px; min-width: 0; }
  .chart-card.wide { grid-column: 1 / -1; }
  .chart-card h2 { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 16px; }
  .chart-wrap { position: relative; height: 240px; }
  .chart-wrap.tall { height: 300px; }
  .chart-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; }
  .chart-header h2 { margin-bottom: 0; }
  .chart-header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .chart-day-count { font-size: 11px; color: var(--muted); }
  .tz-group { display: flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .tz-btn { padding: 3px 10px; background: transparent; border: none; border-right: 1px solid var(--border); color: var(--muted); font-size: 11px; cursor: pointer; transition: background 0.15s, color 0.15s; text-transform: uppercase; letter-spacing: 0.05em; font-weight: 600; }
  .tz-btn:last-child { border-right: none; }
  .tz-btn:hover { background: var(--raised); color: var(--text); }
  .tz-btn.active { background: var(--selected); color: var(--text); }
  .peak-legend { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--muted); }
  .peak-swatch { width: 10px; height: 10px; background: var(--red); border-radius: 2px; display: inline-block; }

  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; padding: 8px 12px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); border-bottom: 1px solid var(--border); white-space: nowrap; }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { color: var(--text); }
  .sort-icon { font-size: 9px; opacity: 0.8; }
  td { padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: var(--raised); }
  .model-tag { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 11px; background: rgba(72,160,199,0.15); color: var(--blue); }
  .cost { color: var(--green); font-family: monospace; }
  .cost-na { color: var(--muted); font-family: monospace; font-size: 11px; }
  .num { font-family: monospace; }
  .muted { color: var(--muted); }
  .section-title { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 12px; }
  .section-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .section-header .section-title { margin-bottom: 0; }
  .export-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 3px 10px; border-radius: 5px; cursor: pointer; font-size: 11px; }
  .export-btn:hover { color: var(--text); border-color: var(--accent); }
  .table-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 20px; margin-bottom: 24px; overflow-x: auto; }
  .table-foot { display: flex; justify-content: flex-end; align-items: center; gap: 12px; margin-top: 12px; }
  .table-foot:empty { margin-top: 0; }
  .show-more-btn { background: transparent; border: 1px solid var(--border); color: var(--muted); padding: 4px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; }
  .show-more-btn:hover { color: var(--text); border-color: var(--accent); }
  .show-more-link { color: var(--blue); text-decoration: none; font-size: 12px; cursor: pointer; }
  .show-more-link:hover { text-decoration: underline; }

  .group-actions { display: flex; gap: 6px; }
  .group-empty { color: var(--muted); font-size: 13px; padding: 8px 0; }
  .group-projects-cell { color: var(--muted); font-size: 12px; max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .modal-backdrop { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.55); z-index: 100; align-items: center; justify-content: center; padding: 20px; }
  .modal-backdrop.open { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--border); border-radius: 10px; width: 100%; max-width: 520px; max-height: 90vh; display: flex; flex-direction: column; }
  .modal-header { padding: 16px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .modal-header h3 { margin: 0; font-size: 14px; font-weight: 600; color: var(--text); }
  .modal-close { background: none; border: none; color: var(--muted); font-size: 18px; cursor: pointer; line-height: 1; }
  .modal-close:hover { color: var(--text); }
  .modal-body { padding: 16px 20px; overflow-y: auto; flex: 1; }
  .modal-body label.field-label { display: block; font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px; }
  .modal-body input[type=text] { width: 100%; background: var(--raised); border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 6px; font-size: 13px; box-sizing: border-box; }
  .modal-body input[type=text]:focus { outline: none; border-color: var(--accent); }
  .modal-projects { margin-top: 14px; border: 1px solid var(--border); border-radius: 6px; max-height: 280px; overflow-y: auto; }
  .modal-projects .proj-row { display: flex; align-items: center; gap: 8px; padding: 6px 10px; font-size: 13px; border-bottom: 1px solid var(--border); }
  .modal-projects .proj-row:last-child { border-bottom: none; }
  .modal-projects .proj-row.disabled { color: var(--muted); }
  .modal-projects .proj-row .taken-tag { margin-left: auto; font-size: 11px; color: var(--muted); font-style: italic; }
  .modal-footer { padding: 12px 20px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 8px; }
  .modal-btn { background: var(--card); border: 1px solid var(--border); color: var(--text); padding: 6px 14px; border-radius: 6px; cursor: pointer; font-size: 12px; }
  .modal-btn:hover { border-color: var(--accent); }
  .modal-btn.primary { background: var(--blue); border-color: var(--blue); color: #fff; }
  .modal-btn.primary:hover { filter: brightness(1.1); }
  .modal-error { color: var(--red, #d97171); font-size: 12px; margin-top: 8px; min-height: 16px; }
  .modal-body input[type=date], .modal-body input[type=number] { width: 100%; background: var(--raised); border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 6px; font-size: 13px; box-sizing: border-box; }
  .modal-body input[type=date]:focus, .modal-body input[type=number]:focus { outline: none; border-color: var(--accent); }
  .invoice-list { margin-top: 4px; display: flex; flex-direction: column; gap: 4px; max-height: 240px; overflow-y: auto; }
  .invoice-row { display: grid; grid-template-columns: 120px 1fr auto; align-items: center; gap: 12px; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; }
  .invoice-row .inv-amount { font-family: monospace; color: var(--green); }
  .invoice-row .inv-delete { background: transparent; border: none; color: var(--muted); cursor: pointer; font-size: 14px; padding: 2px 6px; }
  .invoice-row .inv-delete:hover { color: var(--red, #d97171); }
  .real-cost { color: var(--blue); font-family: monospace; }
  .export-btn.active { color: var(--text); border-color: var(--accent); background: var(--raised); }
  .wasted-cost { color: var(--muted); font-family: monospace; }
  .wasted-cost.hit { color: var(--red, #d97171); }

  footer { border-top: 1px solid var(--border); padding: 20px 24px; margin-top: 8px; }
  .footer-content { max-width: 1400px; margin: 0 auto; }
  .footer-content p { color: var(--muted); font-size: 12px; line-height: 1.7; margin-bottom: 4px; }
  .footer-content p:last-child { margin-bottom: 0; }
  .footer-content a { color: var(--blue); text-decoration: none; }
  .footer-content a:hover { text-decoration: underline; }

  @media (max-width: 768px) { .charts-grid { grid-template-columns: 1fr; } .chart-card.wide { grid-column: 1; } }
</style>
</head>
<body>
<header>
  <div class="header-title">
    <span class="header-icon" role="img" aria-label="Claude Usage"></span>
    <h1>Claude Code Usage</h1>
  </div>
  <div class="meta" id="meta">Loading...</div>
  <div class="header-actions">
    <button id="rescan-btn" onclick="triggerRescan()" title="Scan for new activity and add it to the database. Existing history is always kept.">&#x21bb; Rescan</button>
    <button id="rebuild-btn" onclick="triggerRebuild()" title="Delete the database and rebuild it from the transcripts still on disk. Claude Code prunes old transcripts, so this can permanently drop history. A backup is taken first.">Rebuild&hellip;</button>
  </div>
</header>

<div id="filter-bar">
  <!-- Hidden unless the machine actually has more than one Claude account -->
  <span id="account-filter" hidden>
    <div class="filter-label">Account</div>
    <div class="range-group" id="account-buttons"></div>
    <div class="filter-sep"></div>
  </span>
  <div class="filter-label">Models</div>
  <div id="model-checkboxes"></div>
  <button class="filter-btn" onclick="selectAllModels()">All</button>
  <button class="filter-btn" onclick="clearAllModels()">None</button>
  <div class="filter-sep"></div>
  <div class="filter-label">Range</div>
  <div class="range-group" id="range-buttons">
    <button class="range-btn" data-range="today" onclick="setRange('today')">Today</button>
    <button class="range-btn" data-range="week" onclick="setRange('week')">This Week</button>
    <button class="range-btn" data-range="month" onclick="setRange('month')">This Month</button>
    <button class="range-btn" data-range="prev-month" onclick="setRange('prev-month')">Prev Month</button>
    <button class="range-btn" data-range="7d"  onclick="setRange('7d')">7d</button>
    <button class="range-btn" data-range="30d" onclick="setRange('30d')">30d</button>
    <button class="range-btn" data-range="90d" onclick="setRange('90d')">90d</button>
    <button class="range-btn" data-range="all" onclick="setRange('all')">All</button>
  </div>
</div>

<div class="container">
  <div class="stats-row" id="stats-row"></div>
  <div class="charts-grid">
    <div class="chart-card wide">
      <h2 id="daily-chart-title">Daily Token Usage</h2>
      <div class="chart-wrap tall"><canvas id="chart-daily"></canvas></div>
    </div>
    <div class="chart-card wide">
      <div class="chart-header">
        <h2 id="hourly-chart-title">Average Hourly Distribution</h2>
        <div class="chart-header-right">
          <span class="peak-legend" title="Mon–Fri 05:00–11:00 PT — Anthropic peak-hour throttling window"><span class="peak-swatch"></span>Peak hours (PT)</span>
          <span class="chart-day-count" id="hourly-day-count"></span>
          <div class="tz-group">
            <button class="tz-btn" data-tz="local" onclick="setHourlyTZ('local')">Local</button>
            <button class="tz-btn" data-tz="utc"   onclick="setHourlyTZ('utc')">UTC</button>
          </div>
        </div>
      </div>
      <div class="chart-wrap"><canvas id="chart-hourly"></canvas></div>
    </div>
    <div class="chart-card">
      <h2>By Model</h2>
      <div class="chart-wrap"><canvas id="chart-model"></canvas></div>
    </div>
    <div class="chart-card">
      <h2>Top Projects by Tokens</h2>
      <div class="chart-wrap"><canvas id="chart-project"></canvas></div>
    </div>
  </div>
  <div class="table-card">
    <div class="section-title">Cost by Model</div>
    <table>
      <thead><tr>
        <th>Model</th>
        <th class="sortable" onclick="setModelSort('turns')">Turns <span class="sort-icon" id="msort-turns"></span></th>
        <th class="sortable" onclick="setModelSort('input')">Input <span class="sort-icon" id="msort-input"></span></th>
        <th class="sortable" onclick="setModelSort('output')">Output <span class="sort-icon" id="msort-output"></span></th>
        <th class="sortable" onclick="setModelSort('cache_read')">Cache Read <span class="sort-icon" id="msort-cache_read"></span></th>
        <th class="sortable" onclick="setModelSort('cache_creation')">Cache Creation <span class="sort-icon" id="msort-cache_creation"></span></th>
        <th class="sortable" onclick="setModelSort('cost')">Est. Cost <span class="sort-icon" id="msort-cost"></span></th>
      </tr></thead>
      <tbody id="model-cost-body"></tbody>
    </table>
    <div class="table-foot" id="model-cost-foot"></div>
  </div>
  <div class="table-card">
    <div class="section-header"><div class="section-title">Recent Sessions</div><button class="export-btn" onclick="exportSessionsCSV()" title="Export all filtered sessions to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Session</th>
        <th>Project</th>
        <th class="sortable" onclick="setSessionSort('last')">Last Active <span class="sort-icon" id="sort-icon-last"></span></th>
        <th class="sortable" onclick="setSessionSort('duration_min')">Duration <span class="sort-icon" id="sort-icon-duration_min"></span></th>
        <th>Model</th>
        <th class="sortable" onclick="setSessionSort('turns')">Turns <span class="sort-icon" id="sort-icon-turns"></span></th>
        <th class="sortable" onclick="setSessionSort('input')">Input <span class="sort-icon" id="sort-icon-input"></span></th>
        <th class="sortable" onclick="setSessionSort('output')">Output <span class="sort-icon" id="sort-icon-output"></span></th>
        <th class="sortable" onclick="setSessionSort('cost')">Est. Cost <span class="sort-icon" id="sort-icon-cost"></span></th>
      </tr></thead>
      <tbody id="sessions-body"></tbody>
    </table>
    <div class="table-foot" id="sessions-foot"></div>
  </div>
  <div class="table-card">
    <div class="section-header">
      <div class="section-title">Anthropic Invoices</div>
      <div style="display:flex; gap:6px; align-items:center;">
        <span id="plan-chip" class="export-btn" onclick="openPlanEditor(false)" title="Change plan" style="cursor:pointer;">Plan: not set</span>
        <button class="export-btn" onclick="openInvoiceEditor()" title="Add an invoice from claude.com">+ Add Invoice</button>
      </div>
    </div>
    <div id="invoice-empty" class="group-empty">No invoices or plan yet. Pick a plan or add invoices to compute Real Cost.</div>
    <div id="invoice-list" class="invoice-list"></div>
  </div>
  <div class="table-card">
    <div class="section-header">
      <div class="section-title">Budget vs Usage</div>
      <div style="display:flex; gap:6px; align-items:center;">
        <span style="font-size:11px; color:var(--muted);">Budget</span>
        <input id="budget-weekly-input" type="number" min="0" step="100000" style="width:110px; background:var(--raised); border:1px solid var(--border); color:var(--text); padding:3px 8px; border-radius:5px; font-size:11px;" placeholder="weekly" oninput="setBudget('weekly', this.value)" />
        <input id="budget-monthly-input" type="number" min="0" step="100000" style="width:110px; background:var(--raised); border:1px solid var(--border); color:var(--text); padding:3px 8px; border-radius:5px; font-size:11px;" placeholder="monthly" oninput="setBudget('monthly', this.value)" />
        <button id="budget-tab-week"  class="export-btn" onclick="setBudgetView('week')">Week</button>
        <button id="budget-tab-month" class="export-btn" onclick="setBudgetView('month')">Month</button>
      </div>
    </div>
    <div id="budget-empty" class="group-empty">Pick a plan or enter a budget to see how many tokens go unused each period.</div>
    <div style="font-size:11px; color:var(--muted); margin-bottom:10px;">
      Plan defaults are <strong>rough guesses</strong> (Anthropic doesn't publish per-week token caps) &mdash; type your own number to override.
      "Used" counts input + output + cache writes; cache <em>reads</em> are excluded (they dominate and don't reflect plan metering).
    </div>
    <table id="budget-table" style="display:none;">
      <thead><tr>
        <th id="budget-period-head">Week</th>
        <th>Used</th>
        <th>Budget</th>
        <th>Wasted</th>
        <th title="Wasted tokens valued at Opus output rate ($25/MTok)">Wasted @ Opus</th>
      </tr></thead>
      <tbody id="budget-body"></tbody>
    </table>
  </div>
  <div class="table-card">
    <div class="section-header">
      <div class="section-title">Cost by Group</div>
      <div style="display:flex; gap:6px;">
        <button class="export-btn" onclick="openGroupEditor(null)" title="Create a new group">+ New Group</button>
        <button class="export-btn" onclick="exportGroupsCSV()" title="Export groups to CSV">&#x2913; CSV</button>
      </div>
    </div>
    <div id="group-cost-empty" class="group-empty">No groups yet. Click <strong>+ New Group</strong> to bundle projects.</div>
    <table id="group-cost-table" style="display:none;">
      <thead><tr>
        <th>Group</th>
        <th>Projects</th>
        <th>Sessions</th>
        <th>Turns</th>
        <th>Input</th>
        <th>Output</th>
        <th>Est. Cost</th>
        <th>Real Cost</th>
        <th></th>
      </tr></thead>
      <tbody id="group-cost-body"></tbody>
    </table>
  </div>
  <div class="table-card">
    <div class="section-header"><div class="section-title">Cost by Project</div><button class="export-btn" onclick="exportProjectsCSV()" title="Export all projects to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Project</th>
        <th class="sortable" onclick="setProjectSort('sessions')">Sessions <span class="sort-icon" id="psort-sessions"></span></th>
        <th class="sortable" onclick="setProjectSort('turns')">Turns <span class="sort-icon" id="psort-turns"></span></th>
        <th class="sortable" onclick="setProjectSort('input')">Input <span class="sort-icon" id="psort-input"></span></th>
        <th class="sortable" onclick="setProjectSort('output')">Output <span class="sort-icon" id="psort-output"></span></th>
        <th class="sortable" onclick="setProjectSort('cost')">Est. Cost <span class="sort-icon" id="psort-cost"></span></th>
        <th class="sortable" onclick="setProjectSort('real_cost')">Real Cost <span class="sort-icon" id="psort-real_cost"></span></th>
      </tr></thead>
      <tbody id="project-cost-body"></tbody>
    </table>
    <div class="table-foot" id="project-cost-foot"></div>
  </div>
  <div class="table-card">
    <div class="section-header"><div class="section-title">Cost by Project &amp; Branch</div><button class="export-btn" onclick="exportProjectBranchCSV()" title="Export project+branch breakdown to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Project</th>
        <th>Branch</th>
        <th class="sortable" onclick="setProjectBranchSort('sessions')">Sessions <span class="sort-icon" id="pbsort-sessions"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('turns')">Turns <span class="sort-icon" id="pbsort-turns"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('input')">Input <span class="sort-icon" id="pbsort-input"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('output')">Output <span class="sort-icon" id="pbsort-output"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('cost')">Est. Cost <span class="sort-icon" id="pbsort-cost"></span></th>
      </tr></thead>
      <tbody id="project-branch-cost-body"></tbody>
    </table>
    <div class="table-foot" id="project-branch-cost-foot"></div>
  </div>
</div>

<footer>
  <div class="footer-content">
    <p>Cost estimates based on Anthropic API pricing (<a href="https://claude.com/pricing#api" target="_blank">claude.com/pricing#api</a>) as of May 2026. Only models containing <em>fable</em>, <em>opus</em>, <em>sonnet</em>, or <em>haiku</em> in the name are included in cost calculations. Actual costs for Max/Pro subscribers differ from API pricing.</p>
    <p>
      GitHub: <a href="https://github.com/phuryn/claude-usage" target="_blank">https://github.com/phuryn/claude-usage</a>
      &nbsp;&middot;&nbsp;
      Created by: <a href="https://www.productcompass.pm" target="_blank">The Product Compass Newsletter</a>
      &nbsp;&middot;&nbsp;
      License: MIT
    </p>
  </div>
</footer>

<div id="plan-modal" class="modal-backdrop" onclick="if(event.target===this)closePlanEditor()">
  <div class="modal" role="dialog" aria-labelledby="plan-modal-title">
    <div class="modal-header">
      <h3 id="plan-modal-title">Your Claude plan</h3>
      <button class="modal-close" onclick="closePlanEditor()" aria-label="Close">&times;</button>
    </div>
    <div class="modal-body">
      <div style="color:var(--muted); font-size:13px; margin-bottom:12px;">
        Pick your plan and every month with usage will get a baseline cost of that plan's monthly fee. Manual invoices, when added, always override the plan for that month.
      </div>
      <div style="display:flex; flex-direction:column; gap:6px;">
        <button class="modal-btn" style="text-align:left;" onclick="setPlan('pro')">Pro &mdash; $20 / month</button>
        <button class="modal-btn" style="text-align:left;" onclick="setPlan('max5')">Max 5&times; &mdash; $100 / month</button>
        <button class="modal-btn" style="text-align:left;" onclick="setPlan('max20')">Max 20&times; &mdash; $200 / month</button>
        <button class="modal-btn" style="text-align:left;" onclick="setPlan(null)">None &mdash; I'll add invoices manually</button>
      </div>
    </div>
  </div>
</div>

<div id="invoice-modal" class="modal-backdrop" onclick="if(event.target===this)closeInvoiceEditor()">
  <div class="modal" role="dialog" aria-labelledby="invoice-modal-title">
    <div class="modal-header">
      <h3 id="invoice-modal-title">Add Invoice</h3>
      <button class="modal-close" onclick="closeInvoiceEditor()" aria-label="Close">&times;</button>
    </div>
    <div class="modal-body">
      <label class="field-label" for="invoice-date-input">Invoice date</label>
      <input id="invoice-date-input" type="date" />
      <label class="field-label" style="margin-top:14px;" for="invoice-amount-input">Amount (USD)</label>
      <input id="invoice-amount-input" type="number" min="0" step="0.01" placeholder="200.00" />
      <div id="invoice-modal-error" class="modal-error"></div>
    </div>
    <div class="modal-footer">
      <button class="modal-btn" onclick="closeInvoiceEditor()">Cancel</button>
      <button class="modal-btn primary" onclick="saveInvoiceFromEditor()">Save</button>
    </div>
  </div>
</div>

<div id="group-modal" class="modal-backdrop" onclick="if(event.target===this)closeGroupEditor()">
  <div class="modal" role="dialog" aria-labelledby="group-modal-title">
    <div class="modal-header">
      <h3 id="group-modal-title">New Group</h3>
      <button class="modal-close" onclick="closeGroupEditor()" aria-label="Close">&times;</button>
    </div>
    <div class="modal-body">
      <label class="field-label" for="group-name-input">Group name</label>
      <input id="group-name-input" type="text" placeholder="e.g. TrueSelf" maxlength="60" />
      <label class="field-label" style="margin-top:14px;">Projects</label>
      <div id="modal-projects" class="modal-projects"></div>
      <div id="group-modal-error" class="modal-error"></div>
    </div>
    <div class="modal-footer">
      <button class="modal-btn" onclick="closeGroupEditor()">Cancel</button>
      <button class="modal-btn primary" onclick="saveGroupFromEditor()">Save</button>
    </div>
  </div>
</div>

<script>
// ── Helpers ────────────────────────────────────────────────────────────────
function esc(s) {
  const d = document.createElement('div');
  d.textContent = String(s);
  return d.innerHTML;
}

// ── State ──────────────────────────────────────────────────────────────────
let rawData = null;
let selectedModels = new Set();
let selectedRange = '30d';
// '' = combined (every account, including sessions the scanner couldn't attribute)
let selectedAccount = '';
let charts = {};
let sessionSortCol = 'last';
let modelSortCol = 'cost';
let modelSortDir = 'desc';
let projectSortCol = 'cost';
let projectSortDir = 'desc';
let branchSortCol = 'cost';
let branchSortDir = 'desc';
let lastFilteredSessions = [];
let lastByModel = [];
let lastByProject = [];
let lastByProjectBranch = [];
let lastByGroup = [];
let sessionSortDir = 'desc';

// ── Project groups (localStorage-backed) ──────────────────────────────────
const GROUPS_LS_KEY = 'cu_project_groups_v1';
let projectGroups = loadGroups();
let editingGroupId = null;

function loadGroups() {
  try {
    const raw = localStorage.getItem(GROUPS_LS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(g => g && typeof g.name === 'string' && Array.isArray(g.projects));
  } catch (e) { return []; }
}
function saveGroups() {
  try { localStorage.setItem(GROUPS_LS_KEY, JSON.stringify(projectGroups)); } catch (e) {}
}
function genGroupId() {
  return 'g_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
}
function projectToGroupMap(excludeId) {
  const m = {};
  for (const g of projectGroups) {
    if (g.id === excludeId) continue;
    for (const p of g.projects) m[p] = g;
  }
  return m;
}
function allKnownProjects() {
  if (!rawData || !rawData.sessions_all) return [];
  const set = new Set();
  for (const s of rawData.sessions_all) set.add(s.project);
  return Array.from(set).sort((a, b) => a.localeCompare(b));
}
// ── Budget vs Usage (localStorage-backed) ────────────────────────────────
const BUDGET_LS_KEY = 'cu_budget_v1';
// ROUGH GUESSES — Anthropic does not publish per-week token caps for Claude
// Code plans; limits are enforced as rolling usage windows, not token counts.
// These are placeholders scaled 1x/5x/20x. Override with your own number.
const DEFAULT_WEEKLY_BUDGET_TOKENS = {
  pro:   10_000_000,
  max5:  50_000_000,
  max20: 200_000_000,
};
const OPUS_OUTPUT_RATE_PER_MTOK = 25.0;
let budgetOverrides = loadBudget();
let budgetView = 'week';
const WEEKS_SHOWN = 8;
const MONTHS_SHOWN = 6;
function loadBudget() {
  try {
    const raw = localStorage.getItem(BUDGET_LS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch(e) { return {}; }
}
function saveBudget() {
  try { localStorage.setItem(BUDGET_LS_KEY, JSON.stringify(budgetOverrides)); } catch(e) {}
}
function weeklyBudget() {
  if (budgetOverrides.weekly && budgetOverrides.weekly > 0) return budgetOverrides.weekly;
  if (currentPlan) return DEFAULT_WEEKLY_BUDGET_TOKENS[currentPlan] || 0;
  return 0;
}
function monthlyBudget() {
  if (budgetOverrides.monthly && budgetOverrides.monthly > 0) return budgetOverrides.monthly;
  const w = weeklyBudget();
  return w > 0 ? Math.round(w * 4.345) : 0;
}
function setBudget(kind, value) {
  const n = parseFloat(value);
  if (isFinite(n) && n > 0) budgetOverrides[kind] = Math.round(n);
  else delete budgetOverrides[kind];
  saveBudget();
  renderBudgetTable();
}
function setBudgetView(v) {
  budgetView = v;
  document.getElementById('budget-tab-week').classList.toggle('active', v === 'week');
  document.getElementById('budget-tab-month').classList.toggle('active', v === 'month');
  document.getElementById('budget-period-head').textContent = v === 'week' ? 'Week' : 'Month';
  renderBudgetTable();
}
function isoWeekKey(dateStr) {
  const d = new Date(Date.UTC(+dateStr.slice(0,4), +dateStr.slice(5,7)-1, +dateStr.slice(8,10)));
  const dayNum = (d.getUTCDay() + 6) % 7;
  d.setUTCDate(d.getUTCDate() - dayNum + 3);
  const firstThursday = new Date(Date.UTC(d.getUTCFullYear(), 0, 4));
  const firstThursdayDayNum = (firstThursday.getUTCDay() + 6) % 7;
  firstThursday.setUTCDate(firstThursday.getUTCDate() - firstThursdayDayNum + 3);
  const week = 1 + Math.round((d - firstThursday) / (7 * 86400000));
  return d.getUTCFullYear() + '-W' + String(week).padStart(2, '0');
}
function monthKey(dateStr) { return (dateStr || '').slice(0, 7); }
function currentPeriodKeys() {
  const today = new Date();
  const ymd = today.getUTCFullYear() + '-' + String(today.getUTCMonth()+1).padStart(2,'0') + '-' + String(today.getUTCDate()).padStart(2,'0');
  if (budgetView === 'week') {
    const keys = [];
    for (let i = WEEKS_SHOWN - 1; i >= 0; i--) {
      const d = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() - i*7));
      const s = d.getUTCFullYear() + '-' + String(d.getUTCMonth()+1).padStart(2,'0') + '-' + String(d.getUTCDate()).padStart(2,'0');
      const k = isoWeekKey(s);
      if (!keys.includes(k)) keys.push(k);
    }
    return keys;
  }
  const keys = [];
  for (let i = MONTHS_SHOWN - 1; i >= 0; i--) {
    const d = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth() - i, 1));
    keys.push(d.getUTCFullYear() + '-' + String(d.getUTCMonth()+1).padStart(2,'0'));
  }
  return keys;
}
function bucketUsage() {
  // Exclude cache_read: in Claude Code it dominates (each turn re-reads the
  // whole context from cache), which inflates "usage" far past anything a
  // plan limit meaningfully meters. Count real work: input + output + cache write.
  const m = {};
  if (!rawData || !rawData.sessions_all) return m;
  const keyFn = budgetView === 'week' ? isoWeekKey : monthKey;
  for (const s of rawData.sessions_all) {
    if (!s.last_date || !matchesAccount(s)) continue;
    const k = keyFn(s.last_date);
    m[k] = (m[k] || 0) + (s.input||0) + (s.output||0) + (s.cache_creation||0);
  }
  return m;
}
function renderBudgetTable() {
  const budget = budgetView === 'week' ? weeklyBudget() : monthlyBudget();
  const emptyEl = document.getElementById('budget-empty');
  const tableEl = document.getElementById('budget-table');
  if (!budget) {
    emptyEl.style.display = '';
    tableEl.style.display = 'none';
    document.getElementById('budget-body').innerHTML = '';
    return;
  }
  emptyEl.style.display = 'none';
  tableEl.style.display = '';
  const buckets = bucketUsage();
  const keys = currentPeriodKeys();
  document.getElementById('budget-body').innerHTML = keys.map(k => {
    const used = buckets[k] || 0;
    const wasted = Math.max(0, budget - used);
    const overspent = used > budget;
    const wastedCost = wasted * OPUS_OUTPUT_RATE_PER_MTOK / 1_000_000;
    const label = budgetView === 'week' ? k : formatMonthLabel(k);
    return `<tr>
      <td>${esc(label)}</td>
      <td class="num">${fmt(used)}</td>
      <td class="num">${fmt(budget)}</td>
      <td class="num">${overspent ? '<span class="wasted-cost hit">over by ' + fmt(used-budget) + '</span>' : fmt(wasted)}</td>
      <td class="wasted-cost${overspent ? ' hit' : ''}">${overspent ? '&mdash;' : '$' + wastedCost.toFixed(2)}</td>
    </tr>`;
  }).join('');
}
function formatMonthLabel(ym) {
  const [y, m] = ym.split('-');
  const names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return names[+m - 1] + ' ' + y;
}
function refreshBudgetInputs() {
  const wIn = document.getElementById('budget-weekly-input');
  const mIn = document.getElementById('budget-monthly-input');
  if (!wIn || !mIn) return;
  wIn.placeholder = weeklyBudget() > 0 ? String(weeklyBudget()) : 'weekly';
  mIn.placeholder = monthlyBudget() > 0 ? String(monthlyBudget()) : 'monthly';
  wIn.value = budgetOverrides.weekly || '';
  mIn.value = budgetOverrides.monthly || '';
}

// ── Plan (localStorage-backed) ────────────────────────────────────────────
const PLAN_LS_KEY = 'cu_plan_v1';
const PLAN_INFO = {
  pro:   { price: 20,  label: 'Pro ($20/mo)' },
  max5:  { price: 100, label: 'Max 5× ($100/mo)' },
  max20: { price: 200, label: 'Max 20× ($200/mo)' },
};
let currentPlan = loadPlan();
function loadPlan() {
  try {
    const v = localStorage.getItem(PLAN_LS_KEY);
    return (v && PLAN_INFO[v]) ? v : null;
  } catch (e) { return null; }
}
function savePlan() {
  try {
    if (currentPlan) localStorage.setItem(PLAN_LS_KEY, currentPlan);
    else localStorage.removeItem(PLAN_LS_KEY);
  } catch (e) {}
}
function openPlanEditor(_initial) {
  document.getElementById('plan-modal').classList.add('open');
}
function closePlanEditor() {
  document.getElementById('plan-modal').classList.remove('open');
}
function setPlan(plan) {
  currentPlan = (plan && PLAN_INFO[plan]) ? plan : null;
  savePlan();
  closePlanEditor();
  renderPlanChip();
  renderInvoiceList();
  refreshBudgetInputs();
  renderBudgetTable();
  applyFilter();
}
function renderPlanChip() {
  const el = document.getElementById('plan-chip');
  if (!el) return;
  el.textContent = currentPlan ? 'Plan: ' + PLAN_INFO[currentPlan].label : 'Plan: not set';
}

// ── Invoices (localStorage-backed) ────────────────────────────────────────
const INVOICES_LS_KEY = 'cu_invoices_v1';
let invoices = loadInvoices();
let invoiceMonthRatio = {};

function loadInvoices() {
  try {
    const raw = localStorage.getItem(INVOICES_LS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(i => i && typeof i.date === 'string' && typeof i.amount === 'number');
  } catch (e) { return []; }
}
function saveInvoices() {
  try { localStorage.setItem(INVOICES_LS_KEY, JSON.stringify(invoices)); } catch (e) {}
}
function genInvoiceId() {
  return 'i_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
}
// An invoice belongs to the account that was selected when it was entered.
// Legacy invoices (saved before accounts existed) carry '' and so count only
// toward Combined — the same bucket their amounts were originally entered for.
function invoicesInScope() {
  if (selectedAccount === '') return invoices;
  return invoices.filter(inv => (inv.account || '') === selectedAccount);
}

function computeInvoiceMonthRatio() {
  const manualActual = {};
  for (const inv of invoicesInScope()) {
    const ym = (inv.date || '').slice(0, 7);
    if (!ym) continue;
    manualActual[ym] = (manualActual[ym] || 0) + inv.amount;
  }
  const estimated = {};
  const monthsWithUsage = new Set();
  if (rawData && rawData.sessions_all) {
    for (const s of rawData.sessions_all) {
      const ym = (s.last_date || '').slice(0, 7);
      if (!ym || !matchesAccount(s)) continue;
      monthsWithUsage.add(ym);
      estimated[ym] = (estimated[ym] || 0) + calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    }
  }
  const actual = {};
  const planPrice = currentPlan ? PLAN_INFO[currentPlan].price : 0;
  if (planPrice > 0) {
    for (const ym of monthsWithUsage) actual[ym] = planPrice;
  }
  for (const ym of Object.keys(manualActual)) actual[ym] = manualActual[ym];
  const r = {};
  for (const ym of Object.keys(actual)) {
    r[ym] = estimated[ym] > 0 ? actual[ym] / estimated[ym] : null;
  }
  return r;
}
function sessionRealCost(s) {
  const ym = (s.last_date || '').slice(0, 7);
  const r = invoiceMonthRatio[ym];
  if (r == null) return null;
  const est = calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
  return est * r;
}

function aggregateGroups(byProject) {
  const idx = {};
  for (const p of byProject) idx[p.project] = p;
  return projectGroups.map(g => {
    const totals = {
      id: g.id, name: g.name, projects: g.projects.slice(),
      input: 0, output: 0, cache_read: 0, cache_creation: 0,
      turns: 0, sessions: 0, cost: 0, project_count: 0,
      real_cost: null, _has_real: false,
    };
    for (const name of g.projects) {
      const p = idx[name]; if (!p) continue;
      totals.input          += p.input;
      totals.output         += p.output;
      totals.cache_read     += p.cache_read;
      totals.cache_creation += p.cache_creation;
      totals.turns          += p.turns;
      totals.sessions       += p.sessions;
      totals.cost           += p.cost;
      totals.project_count++;
      if (p._has_real) {
        totals.real_cost = (totals.real_cost || 0) + (p.real_cost || 0);
        totals._has_real = true;
      }
    }
    return totals;
  }).sort((a, b) => b.cost - a.cost);
}

// Tables reveal rows in steps: 10 -> 25 -> 50, capped at 50 because rendering
// more than that visibly hurts performance. Past 50 the footer offers a
// "Download CSV to see more" link instead of another in-table step, plus a
// Show less button that resets straight back to 10. Limits persist across
// re-renders so sorting/filtering keeps the user's chosen depth (visible rows
// always reflect the active sort).
const TABLE_STEPS = [10, 25, 50];
const TABLE_MAX = TABLE_STEPS[TABLE_STEPS.length - 1];  // hard cap on in-table rows
function nextTableLimit(current, total) {
  for (const s of TABLE_STEPS) {
    if (s > current && s < total) return s;
  }
  return Math.min(total, TABLE_MAX);  // reveal everything, but never past the cap
}
let modelLimit = TABLE_STEPS[0];
let sessionsLimit = TABLE_STEPS[0];
let projectLimit = TABLE_STEPS[0];
let branchLimit = TABLE_STEPS[0];
let hourlyTZ = 'local';  // 'local' or 'utc'

// ── Peak-hour config ───────────────────────────────────────────────────────
// Anthropic throttles Mon–Fri 05:00–11:00 PT. We approximate as fixed UTC hours
// 12–17 (matches PDT; during PST the window shifts by 1h — accepted simplification).
const PEAK_HOURS_UTC = new Set([12, 13, 14, 15, 16, 17]);

// Local-timezone offset in hours (signed). Fractional offsets (e.g. India UTC+5:30)
// are rounded to the nearest hour for bucket alignment.
function localOffsetHours() {
  return Math.round(-new Date().getTimezoneOffset() / 60);
}

// Return the UTC hour (0–23) corresponding to a displayed-hour bucket.
function displayHourToUTC(displayHour, tzMode) {
  if (tzMode === 'utc') return displayHour;
  return ((displayHour - localOffsetHours()) % 24 + 24) % 24;
}

// Return the displayed-hour bucket for a UTC hour.
function utcHourToDisplay(utcHour, tzMode) {
  if (tzMode === 'utc') return utcHour;
  return ((utcHour + localOffsetHours()) % 24 + 24) % 24;
}

function isPeakHour(displayHour, tzMode) {
  return PEAK_HOURS_UTC.has(displayHourToUTC(displayHour, tzMode));
}

function formatHourLabel(h) {
  return String(h).padStart(2, '0') + ':00';
}

function tzDisplayName(tzMode) {
  if (tzMode === 'utc') return 'UTC';
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';
  } catch(e) {
    return 'Local';
  }
}

// ── Pricing (Anthropic API, April 2026) ────────────────────────────────────
const PRICING = {
  'claude-fable-5':     { input: 10.00, output: 50.00, cache_write: 12.50, cache_read: 1.00 },
  'claude-opus-4-7':    { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-opus-4-6':    { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-opus-4-5':    { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-sonnet-4-7':  { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-sonnet-4-6':  { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-sonnet-4-5':  { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-haiku-4-7':   { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
  'claude-haiku-4-6':   { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
  'claude-haiku-4-5':   { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
};

function isBillable(model) {
  if (!model) return false;
  const m = model.toLowerCase();
  return m.includes('fable') || m.includes('opus') || m.includes('sonnet') || m.includes('haiku');
}

function getPricing(model) {
  if (!model) return null;
  if (PRICING[model]) return PRICING[model];
  for (const key of Object.keys(PRICING)) {
    if (model.startsWith(key)) return PRICING[key];
  }
  const m = model.toLowerCase();
  if (m.includes('fable'))  return PRICING['claude-fable-5'];
  if (m.includes('opus'))   return PRICING['claude-opus-4-7'];
  if (m.includes('sonnet')) return PRICING['claude-sonnet-4-6'];
  if (m.includes('haiku'))  return PRICING['claude-haiku-4-5'];
  return null;
}

function calcCost(model, inp, out, cacheRead, cacheCreation) {
  if (!isBillable(model)) return 0;
  const p = getPricing(model);
  if (!p) return 0;
  return (
    inp           * p.input       / 1e6 +
    out           * p.output      / 1e6 +
    cacheRead     * p.cache_read  / 1e6 +
    cacheCreation * p.cache_write / 1e6
  );
}

// ── Formatting ─────────────────────────────────────────────────────────────
function fmt(n) {
  if (n >= 1e9) return (n/1e9).toFixed(2)+'B';
  if (n >= 1e6) return (n/1e6).toFixed(2)+'M';
  if (n >= 1e3) return (n/1e3).toFixed(1)+'K';
  return n.toLocaleString();
}
function fmtCost(c)    { return '$' + c.toLocaleString(undefined, { minimumFractionDigits: 4, maximumFractionDigits: 4 }); }
function fmtCostBig(c) { return '$' + c.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }

// ── Chart colors ───────────────────────────────────────────────────────────
// Warm/neutral palette kept in sync with the CSS :root variables so charts match
// the Claude Code interface (less blue). Chart legends/axes use C.axis (a touch
// lighter than --muted so small labels stay legible on the dark card); grid uses
// C.border.
const C = {
  text:   '#BFBFBF',
  muted:  '#4F4F50',
  axis:   '#6F6F70',
  border: '#2C2D2E',
  card:   '#1E1F20',
  blue:   '#48A0C7',
  green:  '#74C991',
  red:    '#C74E39',
  accent: '#d97757',
  amber:  '#D9A84E',
  purple: '#9B7EC7',
  teal:   '#5BB8A3',
  mauve:  '#C77E9B',
};
const TOKEN_COLORS = {
  input:          'rgba(72,160,199,0.85)',   // blue
  output:         'rgba(217,119,87,0.85)',    // accent / coral
  cache_read:     'rgba(116,201,145,0.75)',   // green
  cache_creation: 'rgba(217,168,78,0.75)',    // amber
};
// Hover lifts on a dark theme: bars/series go to full opacity (a touch brighter).
const TOKEN_HOVER = {
  input:          'rgba(72,160,199,1)',
  output:         'rgba(217,119,87,1)',
  cache_read:     'rgba(116,201,145,1)',
  cache_creation: 'rgba(217,168,78,1)',
};
// Donut / categorical palette — warm, Anthropic-leaning (clay, tan, sage, dusty
// blue, mauve, ochre, taupe, terracotta) rather than a saturated rainbow.
const MODEL_COLORS = ['#D97757','#C9A26B','#7FA98C','#6E97A8','#B98AA0','#D9A84E','#A88B6A','#C2705A'];

// Tooltip color swatches: solid fill, no border (Chart.js's default draws a
// bordered box that looked offset/inconsistent). Lines use their solid stroke
// color instead of the translucent area fill.
Chart.defaults.color = C.axis;
// multiKeyBackground defaults to white and is drawn behind each tooltip swatch,
// peeking out as a thin white border on plain-box charts — make it transparent.
Chart.defaults.plugins.tooltip.multiKeyBackground = 'transparent';
Chart.defaults.plugins.tooltip.callbacks.labelColor = (ctx) => {
  const ds = ctx.dataset || {};
  let col = Array.isArray(ds.backgroundColor) ? ds.backgroundColor[ctx.dataIndex] : ds.backgroundColor;
  if (ds.type === 'line') col = ds.borderColor;
  return { borderColor: col, backgroundColor: col, borderWidth: 0 };
};

// Legend visibility must survive repaints (filter changes, auto-refresh, sort) —
// the charts are destroyed and rebuilt each render, which otherwise resets any
// series the user toggled off. We track hidden series by label per chart and
// reapply on rebuild: dataset charts via `dataset.hidden`, the doughnut via
// per-slice data visibility (see applyModelHidden).
const hiddenSeries = { daily: new Set(), hourly: new Set(), project: new Set(), model: new Set() };
function legendToggle(key) {
  return (e, item, legend) => {
    const ci = legend.chart;
    const ds = ci.data.datasets[item.datasetIndex];
    ds.hidden = !ds.hidden;
    if (ds.hidden) hiddenSeries[key].add(ds.label); else hiddenSeries[key].delete(ds.label);
    ci.update();
  };
}

// ── Time range ─────────────────────────────────────────────────────────────
const RANGE_LABELS = { 'today': 'Today', 'week': 'This Week', 'month': 'This Month', 'prev-month': 'Previous Month', '7d': 'Last 7 Days', '30d': 'Last 30 Days', '90d': 'Last 90 Days', 'all': 'All Time' };
const RANGE_TICKS  = { 'today': 1, 'week': 7, 'month': 15, 'prev-month': 15, '7d': 7, '30d': 15, '90d': 13, 'all': 12 };
const VALID_RANGES = Object.keys(RANGE_LABELS);

function rangeIncludesToday(range) {
  if (range === 'all') return true;
  const { start, end } = getRangeBounds(range);
  const today = new Date().toISOString().slice(0, 10);
  if (start && today < start) return false;
  if (end && today > end) return false;
  return true;
}

function getRangeBounds(range) {
  if (range === 'all') return { start: null, end: null };
  const today = new Date();
  const iso = d => d.toISOString().slice(0, 10);
  if (range === 'today') {
    const t = iso(today);
    return { start: t, end: t };
  }
  if (range === 'week') {
    const day = today.getDay();
    const diffToMon = day === 0 ? 6 : day - 1;
    const mon = new Date(today); mon.setDate(today.getDate() - diffToMon);
    const sun = new Date(mon); sun.setDate(mon.getDate() + 6);
    return { start: iso(mon), end: iso(sun) };
  }
  if (range === 'month') {
    const start = new Date(today.getFullYear(), today.getMonth(), 1);
    const end = new Date(today.getFullYear(), today.getMonth() + 1, 0);
    return { start: iso(start), end: iso(end) };
  }
  if (range === 'prev-month') {
    const start = new Date(today.getFullYear(), today.getMonth() - 1, 1);
    const end = new Date(today.getFullYear(), today.getMonth(), 0);
    return { start: iso(start), end: iso(end) };
  }
  const days = range === '7d' ? 7 : range === '30d' ? 30 : 90;
  const d = new Date();
  d.setDate(d.getDate() - days);
  return { start: iso(d), end: null };
}

function readURLRange() {
  const p = new URLSearchParams(window.location.search).get('range');
  return VALID_RANGES.includes(p) ? p : '30d';
}

// ── Account switcher ───────────────────────────────────────────────────────
// Only rendered when the machine has more than one Claude account. Sessions the
// scanner couldn't attribute have account '' and appear in Combined only.
function readURLAccount(allAccounts) {
  const p = new URLSearchParams(window.location.search).get('account');
  return allAccounts.some(a => a.account === p) ? p : '';
}

function buildAccountUI(allAccounts) {
  const wrap = document.getElementById('account-filter');
  const host = document.getElementById('account-buttons');
  if (!wrap || !host) return;

  // A single-account machine gets no switcher at all
  if (allAccounts.length < 2) {
    wrap.hidden = true;
    selectedAccount = '';
    return;
  }

  // Built with listeners rather than inline onclick — account names come from
  // the DB and would otherwise need escaping for both HTML and JS string context
  const entries = allAccounts.map(a => ({ value: a.account, label: a.label, title: a.account }));
  entries.push({ value: '', label: 'Combined', title: 'All accounts combined' });

  host.innerHTML = '';
  entries.forEach(e => {
    const btn = document.createElement('button');
    btn.className = 'range-btn';
    btn.dataset.account = e.value;
    btn.title = e.title;
    btn.textContent = e.label;
    btn.classList.toggle('active', e.value === selectedAccount);
    btn.addEventListener('click', () => setAccount(e.value));
    host.appendChild(btn);
  });
  wrap.hidden = false;
}

function setAccount(account) {
  selectedAccount = account;
  document.querySelectorAll('#account-buttons .range-btn').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.account === account)
  );
  updateURL();
  applyFilter();
  renderBudgetTable();
}

// Combined shows everything; otherwise the row must match the chosen account
function matchesAccount(row) {
  return selectedAccount === '' || row.account === selectedAccount;
}

function setRange(range) {
  selectedRange = range;
  // Scoped to #range-buttons: the account switcher reuses .range-btn styling
  document.querySelectorAll('#range-buttons .range-btn').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.range === range)
  );
  updateURL();
  applyFilter();
  scheduleAutoRefresh();
}

function setHourlyTZ(mode) {
  hourlyTZ = mode;
  document.querySelectorAll('.tz-btn').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.tz === mode)
  );
  applyFilter();
}

// ── Model filter ───────────────────────────────────────────────────────────
function modelPriority(m) {
  const ml = m.toLowerCase();
  if (ml.includes('fable'))  return 0;
  if (ml.includes('opus'))   return 1;
  if (ml.includes('sonnet')) return 2;
  if (ml.includes('haiku'))  return 3;
  return 4;
}

function readURLModels(allModels) {
  const param = new URLSearchParams(window.location.search).get('models');
  if (!param) {
    const billable = allModels.filter(m => isBillable(m));
    // Fallback: if the user only has non-billable / unknown models (e.g. all
    // local-LLM runs), default to all models so the dashboard isn't blank.
    return new Set(billable.length ? billable : allModels);
  }
  const fromURL = new Set(param.split(',').map(s => s.trim()).filter(Boolean));
  return new Set(allModels.filter(m => fromURL.has(m)));
}

function isDefaultModelSelection(allModels) {
  const billable = allModels.filter(m => isBillable(m));
  const expected = billable.length ? billable : allModels;
  if (selectedModels.size !== expected.length) return false;
  return expected.every(m => selectedModels.has(m));
}

function buildFilterUI(allModels) {
  const sorted = [...allModels].sort((a, b) => {
    const pa = modelPriority(a), pb = modelPriority(b);
    return pa !== pb ? pa - pb : a.localeCompare(b);
  });
  selectedModels = readURLModels(allModels);
  const container = document.getElementById('model-checkboxes');
  container.innerHTML = sorted.map(m => {
    const checked = selectedModels.has(m);
    return `<label class="model-cb-label ${checked ? 'checked' : ''}" data-model="${esc(m)}">
      <input type="checkbox" value="${esc(m)}" ${checked ? 'checked' : ''} onchange="onModelToggle(this)">
      ${esc(m)}
    </label>`;
  }).join('');
}

function onModelToggle(cb) {
  const label = cb.closest('label');
  if (cb.checked) { selectedModels.add(cb.value);    label.classList.add('checked'); }
  else            { selectedModels.delete(cb.value); label.classList.remove('checked'); }
  updateURL();
  applyFilter();
}

function selectAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = true; selectedModels.add(cb.value); cb.closest('label').classList.add('checked');
  });
  updateURL(); applyFilter();
}

function clearAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = false; selectedModels.delete(cb.value); cb.closest('label').classList.remove('checked');
  });
  updateURL(); applyFilter();
}

// ── URL persistence ────────────────────────────────────────────────────────
function updateURL() {
  const allModels = Array.from(document.querySelectorAll('#model-checkboxes input')).map(cb => cb.value);
  const params = new URLSearchParams();
  if (selectedRange !== '30d') params.set('range', selectedRange);
  if (selectedAccount) params.set('account', selectedAccount);
  if (!isDefaultModelSelection(allModels)) params.set('models', Array.from(selectedModels).join(','));
  const search = params.toString() ? '?' + params.toString() : '';
  history.replaceState(null, '', window.location.pathname + search);
}

// ── Session sort ───────────────────────────────────────────────────────────
function setSessionSort(col) {
  if (sessionSortCol === col) {
    sessionSortDir = sessionSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    sessionSortCol = col;
    sessionSortDir = 'desc';
  }
  updateSortIcons();
  applyFilter();
}

function updateSortIcons() {
  document.querySelectorAll('.sort-icon').forEach(el => el.textContent = '');
  const icon = document.getElementById('sort-icon-' + sessionSortCol);
  if (icon) icon.textContent = sessionSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortSessions(sessions) {
  return [...sessions].sort((a, b) => {
    let av, bv;
    if (sessionSortCol === 'cost') {
      av = calcCost(a.model, a.input, a.output, a.cache_read, a.cache_creation);
      bv = calcCost(b.model, b.input, b.output, b.cache_read, b.cache_creation);
    } else if (sessionSortCol === 'duration_min') {
      av = parseFloat(a.duration_min) || 0;
      bv = parseFloat(b.duration_min) || 0;
    } else {
      av = a[sessionSortCol] ?? 0;
      bv = b[sessionSortCol] ?? 0;
    }
    if (av < bv) return sessionSortDir === 'desc' ? 1 : -1;
    if (av > bv) return sessionSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

// ── Aggregation & filtering ────────────────────────────────────────────────
function applyFilter() {
  if (!rawData) return;

  const { start, end } = getRangeBounds(selectedRange);

  // Filter daily rows by model + account + date range
  const filteredDaily = rawData.daily_by_model.filter(r =>
    selectedModels.has(r.model) && matchesAccount(r) &&
    (!start || r.day >= start) && (!end || r.day <= end)
  );

  // Daily chart: aggregate by day
  const dailyMap = {};
  for (const r of filteredDaily) {
    if (!dailyMap[r.day]) dailyMap[r.day] = { day: r.day, input: 0, output: 0, cache_read: 0, cache_creation: 0 };
    const d = dailyMap[r.day];
    d.input          += r.input;
    d.output         += r.output;
    d.cache_read     += r.cache_read;
    d.cache_creation += r.cache_creation;
  }
  const daily = Object.values(dailyMap).sort((a, b) => a.day.localeCompare(b.day));

  // By model: aggregate tokens + turns from daily data
  const modelMap = {};
  for (const r of filteredDaily) {
    if (!modelMap[r.model]) modelMap[r.model] = { model: r.model, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0 };
    const m = modelMap[r.model];
    m.input          += r.input;
    m.output         += r.output;
    m.cache_read     += r.cache_read;
    m.cache_creation += r.cache_creation;
    m.turns          += r.turns;
  }

  // Filter sessions by model + account + date range
  const filteredSessions = rawData.sessions_all.filter(s =>
    selectedModels.has(s.model) && matchesAccount(s) &&
    (!start || s.last_date >= start) && (!end || s.last_date <= end)
  );

  // Add session counts into modelMap
  for (const s of filteredSessions) {
    if (modelMap[s.model]) modelMap[s.model].sessions++;
  }

  const byModel = Object.values(modelMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // Recompute month ratios from current invoices + raw sessions
  invoiceMonthRatio = computeInvoiceMonthRatio();

  // By project: aggregate from filtered sessions
  const projMap = {};
  for (const s of filteredSessions) {
    if (!projMap[s.project]) projMap[s.project] = { project: s.project, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0, real_cost: null, _has_real: false };
    const p = projMap[s.project];
    p.input          += s.input;
    p.output         += s.output;
    p.cache_read     += s.cache_read;
    p.cache_creation += s.cache_creation;
    p.turns          += s.turns;
    p.sessions++;
    p.cost += calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    const rc = sessionRealCost(s);
    if (rc != null) {
      p.real_cost = (p.real_cost || 0) + rc;
      p._has_real = true;
    }
  }
  const byProject = Object.values(projMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // By project+branch: aggregate from filtered sessions
  const projBranchMap = {};
  for (const s of filteredSessions) {
    const key = s.project + '\x00' + (s.branch || '');
    if (!projBranchMap[key]) projBranchMap[key] = { project: s.project, branch: s.branch || '', input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0 };
    const pb = projBranchMap[key];
    pb.input          += s.input;
    pb.output         += s.output;
    pb.cache_read     += s.cache_read;
    pb.cache_creation += s.cache_creation;
    pb.turns          += s.turns;
    pb.sessions++;
    pb.cost += calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
  }
  const byProjectBranch = Object.values(projBranchMap).sort((a, b) => b.cost - a.cost);

  // Totals
  const totals = {
    sessions:       filteredSessions.length,
    turns:          byModel.reduce((s, m) => s + m.turns, 0),
    input:          byModel.reduce((s, m) => s + m.input, 0),
    output:         byModel.reduce((s, m) => s + m.output, 0),
    cache_read:     byModel.reduce((s, m) => s + m.cache_read, 0),
    cache_creation: byModel.reduce((s, m) => s + m.cache_creation, 0),
    cost:           byModel.reduce((s, m) => s + calcCost(m.model, m.input, m.output, m.cache_read, m.cache_creation), 0),
  };

  // Hourly aggregation (filtered by model + account + range, then bucketed by UTC hour)
  const hourlySrc = (rawData.hourly_by_model || []).filter(r =>
    selectedModels.has(r.model) && matchesAccount(r) &&
    (!start || r.day >= start) && (!end || r.day <= end)
  );
  const hourlyAgg = aggregateHourly(hourlySrc, hourlyTZ);

  // Update daily chart title
  document.getElementById('daily-chart-title').textContent = 'Daily Token Usage \u2014 ' + RANGE_LABELS[selectedRange];
  document.getElementById('hourly-chart-title').textContent = 'Average Hourly Distribution \u2014 ' + RANGE_LABELS[selectedRange];

  renderStats(totals);
  renderDailyChart(daily);
  renderHourlyChart(hourlyAgg);
  renderModelChart(byModel);
  renderProjectChart(byProject);
  lastFilteredSessions = sortSessions(filteredSessions);
  lastByModel = byModel;
  lastByProject = sortProjects(byProject);
  lastByProjectBranch = sortProjectBranch(byProjectBranch);
  lastByGroup = aggregateGroups(byProject);
  renderSessionsTable(lastFilteredSessions);
  renderModelCostTable(lastByModel);
  renderGroupCostTable(lastByGroup);
  renderProjectCostTable(lastByProject);
  renderProjectBranchCostTable(lastByProjectBranch);
}

// ── Renderers ──────────────────────────────────────────────────────────────
function renderStats(t) {
  const rangeLabel = RANGE_LABELS[selectedRange].toLowerCase();
  const stats = [
    { label: 'Sessions',       value: t.sessions.toLocaleString(), sub: rangeLabel },
    { label: 'Turns',          value: fmt(t.turns),                sub: rangeLabel },
    { label: 'Input Tokens',   value: fmt(t.input),                sub: rangeLabel },
    { label: 'Output Tokens',  value: fmt(t.output),               sub: rangeLabel },
    { label: 'Cache Read',     value: fmt(t.cache_read),           sub: 'from prompt cache' },
    { label: 'Cache Creation', value: fmt(t.cache_creation),       sub: 'writes to prompt cache' },
    { label: 'Est. Cost',      value: fmtCostBig(t.cost),          sub: 'API pricing, May 2026', color: C.green },
  ];
  document.getElementById('stats-row').innerHTML = stats.map(s => `
    <div class="stat-card">
      <div class="label">${s.label}</div>
      <div class="value" style="${s.color ? 'color:' + s.color : ''}">${esc(s.value)}</div>
      ${s.sub ? `<div class="sub">${esc(s.sub)}</div>` : ''}
    </div>
  `).join('');
}

// Bucket rows into 24 hours (display-TZ), summing turns + output, and count
// the unique days in the input so the caller can compute per-day averages.
function aggregateHourly(rows, tzMode) {
  const byHour = {};
  for (let h = 0; h < 24; h++) byHour[h] = { turns: 0, output: 0 };
  const days = new Set();
  for (const r of rows) {
    const displayHour = utcHourToDisplay(r.hour, tzMode);
    byHour[displayHour].turns  += r.turns  || 0;
    byHour[displayHour].output += r.output || 0;
    if (r.day) days.add(r.day);
  }
  const dayCount = days.size;
  const hours = [];
  for (let h = 0; h < 24; h++) {
    hours.push({
      hour:       h,
      avgTurns:   dayCount ? byHour[h].turns  / dayCount : 0,
      avgOutput:  dayCount ? byHour[h].output / dayCount : 0,
      totalTurns: byHour[h].turns,
      peak:       isPeakHour(h, tzMode),
    });
  }
  return { hours, dayCount };
}

function renderHourlyChart(agg) {
  const dayCountEl = document.getElementById('hourly-day-count');
  dayCountEl.textContent = agg.dayCount
    ? agg.dayCount + ' day' + (agg.dayCount === 1 ? '' : 's') + ' averaged · ' + tzDisplayName(hourlyTZ)
    : 'No data · ' + tzDisplayName(hourlyTZ);

  const ctx = document.getElementById('chart-hourly').getContext('2d');
  if (charts.hourly) charts.hourly.destroy();

  const labels = agg.hours.map(h => formatHourLabel(h.hour));
  const turns  = agg.hours.map(h => h.avgTurns);
  const output = agg.hours.map(h => h.avgOutput);
  const barColors      = agg.hours.map(h => h.peak ? 'rgba(199,78,57,0.9)' : TOKEN_COLORS.input);
  const barHoverColors = agg.hours.map(h => h.peak ? 'rgba(199,78,57,1)'   : TOKEN_HOVER.input);

  charts.hourly = new Chart(ctx, {
    data: {
      labels: labels,
      datasets: [
        {
          type: 'bar',
          label: 'Avg turns / hour',
          hidden: hiddenSeries.hourly.has('Avg turns / hour'),
          data: turns,
          backgroundColor: barColors,
          hoverBackgroundColor: barHoverColors,
          pointStyle: 'rect',
          yAxisID: 'y',
          order: 2,
        },
        {
          type: 'line',
          label: 'Avg output tokens / hour',
          hidden: hiddenSeries.hourly.has('Avg output tokens / hour'),
          data: output,
          borderColor: TOKEN_COLORS.output,
          backgroundColor: 'rgba(217,119,87,0.15)',
          borderWidth: 2,
          pointRadius: 2,
          pointHoverRadius: 4,
          pointHoverBackgroundColor: TOKEN_HOVER.output,
          pointStyle: 'circle',
          pointBackgroundColor: TOKEN_COLORS.output,
          pointBorderColor: TOKEN_COLORS.output,
          tension: 0.3,
          yAxisID: 'y1',
          order: 1,
        },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, resizeDelay: 150,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { onClick: legendToggle('hourly'), labels: { color: C.axis, usePointStyle: true, boxWidth: 8, boxHeight: 8 } },
        tooltip: {
          usePointStyle: true,
          callbacks: {
            title: (items) => {
              if (!items.length) return '';
              const idx = items[0].dataIndex;
              const h = agg.hours[idx];
              const base = formatHourLabel(h.hour) + ' ' + tzDisplayName(hourlyTZ);
              return h.peak ? base + ' · Peak — Anthropic US hours' : base;
            },
            label: (item) => {
              if (item.dataset.label && item.dataset.label.indexOf('turns') !== -1) {
                return ' Avg turns: ' + item.parsed.y.toFixed(2);
              }
              return ' Avg output: ' + fmt(item.parsed.y);
            },
          }
        },
      },
      scales: {
        x: { ticks: { color: C.axis, maxRotation: 0, autoSkip: false, font: { size: 10 } }, grid: { color: C.border } },
        y:  { position: 'left',  beginAtZero: true, ticks: { color: C.axis, callback: v => v.toFixed(1) },     grid: { color: C.border }, title: { display: true, text: 'Avg turns / hour',         color: C.axis, font: { size: 11 } } },
        y1: { position: 'right', beginAtZero: true, ticks: { color: C.axis, callback: v => fmt(v) }, grid: { drawOnChartArea: false },   title: { display: true, text: 'Avg output tokens / hour', color: C.axis, font: { size: 11 } } },
      }
    }
  });
}

function renderDailyChart(daily) {
  const ctx = document.getElementById('chart-daily').getContext('2d');
  if (charts.daily) charts.daily.destroy();
  charts.daily = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: daily.map(d => d.day),
      datasets: [
        { label: 'Input',          hidden: hiddenSeries.daily.has('Input'),          data: daily.map(d => d.input),          backgroundColor: TOKEN_COLORS.input,          hoverBackgroundColor: TOKEN_HOVER.input,          stack: 'io',    yAxisID: 'y1' },
        { label: 'Output',         hidden: hiddenSeries.daily.has('Output'),         data: daily.map(d => d.output),         backgroundColor: TOKEN_COLORS.output,         hoverBackgroundColor: TOKEN_HOVER.output,         stack: 'io',    yAxisID: 'y1' },
        { label: 'Cache Read',     hidden: hiddenSeries.daily.has('Cache Read'),     data: daily.map(d => d.cache_read),     backgroundColor: TOKEN_COLORS.cache_read,     hoverBackgroundColor: TOKEN_HOVER.cache_read,     stack: 'cache', yAxisID: 'y' },
        { label: 'Cache Creation', hidden: hiddenSeries.daily.has('Cache Creation'), data: daily.map(d => d.cache_creation), backgroundColor: TOKEN_COLORS.cache_creation, hoverBackgroundColor: TOKEN_HOVER.cache_creation, stack: 'cache', yAxisID: 'y' },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, resizeDelay: 150,
      plugins: { legend: { onClick: legendToggle('daily'), labels: { color: C.axis, boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: C.axis, maxTicksLimit: RANGE_TICKS[selectedRange] }, grid: { color: C.border } },
        y:  { position: 'left',  ticks: { color: C.green, callback: v => fmt(v) }, grid: { color: C.border }, title: { display: true, text: 'Cache', color: C.green } },
        y1: { position: 'right', ticks: { color: C.blue, callback: v => fmt(v) }, grid: { drawOnChartArea: false },    title: { display: true, text: 'Input / Output', color: C.blue } },
      }
    }
  });
}

function renderModelChart(byModel) {
  const ctx = document.getElementById('chart-model').getContext('2d');
  if (charts.model) charts.model.destroy();
  if (!byModel.length) { charts.model = null; return; }
  charts.model = new Chart(ctx, {
    type: 'doughnut',
    data: {
      labels: byModel.map(m => m.model),
      datasets: [{ data: byModel.map(m => m.input + m.output), backgroundColor: MODEL_COLORS, hoverBackgroundColor: MODEL_COLORS, hoverOffset: 8, borderWidth: 2, borderColor: C.card, hoverBorderColor: C.card }]
    },
    options: {
      responsive: true, maintainAspectRatio: false, resizeDelay: 150,
      plugins: {
        legend: {
          position: 'bottom',
          labels: { color: C.axis, boxWidth: 12, font: { size: 11 } },
          onClick: (e, item, legend) => {
            const ci = legend.chart;
            ci.toggleDataVisibility(item.index);
            const label = ci.data.labels[item.index];
            if (!ci.getDataVisibility(item.index)) hiddenSeries.model.add(label); else hiddenSeries.model.delete(label);
            ci.update();
          },
        },
        tooltip: { callbacks: { label: ctx => ` ${ctx.label}: ${fmt(ctx.raw)} tokens` } }
      }
    }
  });
  // Reapply any slices the user toggled off in a previous render.
  byModel.forEach((m, i) => {
    if (hiddenSeries.model.has(m.model) && charts.model.getDataVisibility(i)) charts.model.toggleDataVisibility(i);
  });
  charts.model.update();
}

function renderProjectChart(byProject) {
  const top = byProject.slice(0, 10);
  const ctx = document.getElementById('chart-project').getContext('2d');
  if (charts.project) charts.project.destroy();
  if (!top.length) { charts.project = null; return; }
  charts.project = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: top.map(p => p.project.length > 22 ? '\u2026' + p.project.slice(-20) : p.project),
      datasets: [
        { label: 'Input',  hidden: hiddenSeries.project.has('Input'),  data: top.map(p => p.input),  backgroundColor: TOKEN_COLORS.input,  hoverBackgroundColor: TOKEN_HOVER.input },
        { label: 'Output', hidden: hiddenSeries.project.has('Output'), data: top.map(p => p.output), backgroundColor: TOKEN_COLORS.output, hoverBackgroundColor: TOKEN_HOVER.output },
      ]
    },
    options: {
      indexAxis: 'y', responsive: true, maintainAspectRatio: false, resizeDelay: 150,
      plugins: { legend: { onClick: legendToggle('project'), labels: { color: C.axis, boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: C.axis, callback: v => fmt(v) }, grid: { color: C.border } },
        y: { ticks: { color: C.axis, font: { size: 11 } }, grid: { color: C.border } },
      }
    }
  });
}

// Fills a table card's footer with the row-reveal control. Three states:
//   - more rows fit under the cap        -> "Show more" (plus "Show less" once expanded)
//   - cap reached but more records exist -> "Download CSV to see all (N)" + "Show less"
//   - every row is already visible       -> "Show less"
// "Show less" is hidden at the initial step (nothing to collapse yet). Renders
// nothing when the whole table fits in the first step. Carets: more = down (▾),
// less = up (▴).
function renderTableToggle(footId, total, limit, lessName, moreName, csvName) {
  const foot = document.getElementById(footId);
  if (!foot) return;
  if (total <= TABLE_STEPS[0]) { foot.innerHTML = ''; return; }
  const less = '<button class="show-more-btn" onclick="' + lessName + '()">Show less ▴</button>';
  const more = '<button class="show-more-btn" onclick="' + moreName + '()">Show more ▾</button>';
  let html;
  if (limit < total && limit < TABLE_MAX) {
    // more rows fit under the cap; Show less only once we're past the first step
    html = (limit > TABLE_STEPS[0] ? less : '') + more;
  } else if (limit < total) {           // cap reached, remaining rows only via CSV
    html = '<a class="show-more-link" href="#" onclick="' + csvName + '(); return false;">Download CSV to see all (' + total + ')</a>' + less;
  } else {                              // everything already visible
    html = less;
  }
  foot.innerHTML = html;
}

// After collapsing a table, bring its top back into view — the user may have
// scrolled down through the expanded rows.
function scrollTableToTop(bodyId) {
  const card = document.getElementById(bodyId)?.closest('.table-card');
  if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// "Show more" advances one step (capped at TABLE_MAX); "Show less" resets to 10
// and scrolls back to the top of that table.
function moreModelRows()   { modelLimit    = nextTableLimit(modelLimit,    lastByModel.length);        renderModelCostTable(lastByModel); }
function lessModelRows()   { modelLimit    = TABLE_STEPS[0]; renderModelCostTable(lastByModel);            scrollTableToTop('model-cost-body'); }
function moreSessionRows() { sessionsLimit = nextTableLimit(sessionsLimit, lastFilteredSessions.length); renderSessionsTable(lastFilteredSessions); }
function lessSessionRows() { sessionsLimit = TABLE_STEPS[0]; renderSessionsTable(lastFilteredSessions);    scrollTableToTop('sessions-body'); }
function moreProjectRows() { projectLimit  = nextTableLimit(projectLimit,  lastByProject.length);       renderProjectCostTable(lastByProject); }
function lessProjectRows() { projectLimit  = TABLE_STEPS[0]; renderProjectCostTable(lastByProject);        scrollTableToTop('project-cost-body'); }
function moreBranchRows()  { branchLimit   = nextTableLimit(branchLimit,   lastByProjectBranch.length); renderProjectBranchCostTable(lastByProjectBranch); }
function lessBranchRows()  { branchLimit   = TABLE_STEPS[0]; renderProjectBranchCostTable(lastByProjectBranch); scrollTableToTop('project-branch-cost-body'); }

function renderSessionsTable(sessions) {
  const shown = sessions.slice(0, sessionsLimit);
  document.getElementById('sessions-body').innerHTML = shown.map(s => {
    const cost = calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    const costCell = isBillable(s.model)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    return `<tr>
      <td class="muted" style="font-family:monospace">${esc(s.session_id)}&hellip;</td>
      <td>${esc(s.project)}</td>
      <td class="muted">${esc(s.last)}</td>
      <td class="muted">${esc(s.duration_min)}m</td>
      <td><span class="model-tag">${esc(s.model)}</span></td>
      <td class="num">${s.turns}</td>
      <td class="num">${fmt(s.input)}</td>
      <td class="num">${fmt(s.output)}</td>
      ${costCell}
    </tr>`;
  }).join('');
  renderTableToggle('sessions-foot', sessions.length, sessionsLimit, 'lessSessionRows', 'moreSessionRows', 'exportSessionsCSV');
}

function setModelSort(col) {
  if (modelSortCol === col) {
    modelSortDir = modelSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    modelSortCol = col;
    modelSortDir = 'desc';
  }
  updateModelSortIcons();
  applyFilter();
}

function updateModelSortIcons() {
  document.querySelectorAll('[id^="msort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('msort-' + modelSortCol);
  if (icon) icon.textContent = modelSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortModels(byModel) {
  return [...byModel].sort((a, b) => {
    let av, bv;
    if (modelSortCol === 'cost') {
      av = calcCost(a.model, a.input, a.output, a.cache_read, a.cache_creation);
      bv = calcCost(b.model, b.input, b.output, b.cache_read, b.cache_creation);
    } else {
      av = a[modelSortCol] ?? 0;
      bv = b[modelSortCol] ?? 0;
    }
    if (av < bv) return modelSortDir === 'desc' ? 1 : -1;
    if (av > bv) return modelSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderModelCostTable(byModel) {
  const sorted = sortModels(byModel);
  const shown = sorted.slice(0, modelLimit);
  document.getElementById('model-cost-body').innerHTML = shown.map(m => {
    const cost = calcCost(m.model, m.input, m.output, m.cache_read, m.cache_creation);
    const costCell = isBillable(m.model)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    return `<tr>
      <td><span class="model-tag">${esc(m.model)}</span></td>
      <td class="num">${fmt(m.turns)}</td>
      <td class="num">${fmt(m.input)}</td>
      <td class="num">${fmt(m.output)}</td>
      <td class="num">${fmt(m.cache_read)}</td>
      <td class="num">${fmt(m.cache_creation)}</td>
      ${costCell}
    </tr>`;
  }).join('');
  renderTableToggle('model-cost-foot', sorted.length, modelLimit, 'lessModelRows', 'moreModelRows', 'exportModelCSV');
}

// ── Project cost table sorting ────────────────────────────────────────────
function setProjectSort(col) {
  if (projectSortCol === col) {
    projectSortDir = projectSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    projectSortCol = col;
    projectSortDir = 'desc';
  }
  updateProjectSortIcons();
  applyFilter();
}

function updateProjectSortIcons() {
  document.querySelectorAll('[id^="psort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('psort-' + projectSortCol);
  if (icon) icon.textContent = projectSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjects(byProject) {
  return [...byProject].sort((a, b) => {
    const av = a[projectSortCol] ?? 0;
    const bv = b[projectSortCol] ?? 0;
    if (av < bv) return projectSortDir === 'desc' ? 1 : -1;
    if (av > bv) return projectSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

// ── Project groups: render + editor ───────────────────────────────────────
function renderGroupCostTable(byGroup) {
  const emptyEl = document.getElementById('group-cost-empty');
  const tableEl = document.getElementById('group-cost-table');
  if (!byGroup.length) {
    emptyEl.style.display = '';
    tableEl.style.display = 'none';
    document.getElementById('group-cost-body').innerHTML = '';
    return;
  }
  emptyEl.style.display = 'none';
  tableEl.style.display = '';
  document.getElementById('group-cost-body').innerHTML = byGroup.map(g => {
    const projList = g.projects.length
      ? g.projects.map(esc).join(', ')
      : '<span class="muted">no projects</span>';
    const real = g._has_real
      ? `<span class="real-cost">${fmtCost(g.real_cost)}</span>`
      : `<span class="cost-na">n/a</span>`;
    return `<tr>
      <td><strong>${esc(g.name)}</strong></td>
      <td class="group-projects-cell" title="${esc(g.projects.join(', '))}">${projList}</td>
      <td class="num">${g.sessions}</td>
      <td class="num">${fmt(g.turns)}</td>
      <td class="num">${fmt(g.input)}</td>
      <td class="num">${fmt(g.output)}</td>
      <td class="cost">${fmtCost(g.cost)}</td>
      <td>${real}</td>
      <td><div class="group-actions">
        <button class="export-btn" onclick="openGroupEditor('${g.id}')">Edit</button>
        <button class="export-btn" onclick="deleteGroup('${g.id}')">Delete</button>
      </div></td>
    </tr>`;
  }).join('');
}

// ── Invoices: render + editor ─────────────────────────────────────────────
function renderInvoiceList() {
  const list = document.getElementById('invoice-list');
  const empty = document.getElementById('invoice-empty');
  // Show only the invoices that feed the current view's Real Cost
  const scoped = invoicesInScope();
  if (!scoped.length) {
    if (currentPlan) {
      empty.style.display = 'none';
    } else {
      empty.style.display = '';
    }
    list.innerHTML = '';
    return;
  }
  empty.style.display = 'none';
  const sorted = scoped.slice().sort((a, b) => (b.date || '').localeCompare(a.date || ''));
  list.innerHTML = sorted.map(inv => `<div class="invoice-row">
    <span class="num">${esc(inv.date)}</span>
    <span class="inv-amount">$${inv.amount.toFixed(2)}</span>
    <button class="inv-delete" onclick="deleteInvoice('${inv.id}')" title="Delete">&times;</button>
  </div>`).join('');
}

function openInvoiceEditor() {
  document.getElementById('invoice-modal-title').textContent = 'Add Invoice';
  document.getElementById('invoice-date-input').value = '';
  document.getElementById('invoice-amount-input').value = '';
  document.getElementById('invoice-modal-error').textContent = '';
  document.getElementById('invoice-modal').classList.add('open');
  setTimeout(() => document.getElementById('invoice-date-input').focus(), 0);
}
function closeInvoiceEditor() {
  document.getElementById('invoice-modal').classList.remove('open');
}
function saveInvoiceFromEditor() {
  const date = document.getElementById('invoice-date-input').value.trim();
  const amountStr = document.getElementById('invoice-amount-input').value.trim();
  const errEl = document.getElementById('invoice-modal-error');
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) { errEl.textContent = 'Please pick a valid date.'; return; }
  const amount = parseFloat(amountStr);
  if (!isFinite(amount) || amount <= 0) { errEl.textContent = 'Amount must be a positive number.'; return; }
  // Tag with the account being viewed, so each account's bills stay its own
  invoices.push({ id: genInvoiceId(), date, amount, account: selectedAccount });
  saveInvoices();
  closeInvoiceEditor();
  renderInvoiceList();
  applyFilter();
}
function deleteInvoice(id) {
  const inv = invoices.find(x => x.id === id);
  if (!inv) return;
  if (!confirm('Delete invoice ' + inv.date + ' ($' + inv.amount.toFixed(2) + ')?')) return;
  invoices = invoices.filter(x => x.id !== id);
  saveInvoices();
  renderInvoiceList();
  applyFilter();
}

function openGroupEditor(groupId) {
  editingGroupId = groupId || null;
  const existing = editingGroupId
    ? projectGroups.find(g => g.id === editingGroupId)
    : null;
  document.getElementById('group-modal-title').textContent = existing ? 'Edit Group' : 'New Group';
  document.getElementById('group-name-input').value = existing ? existing.name : '';
  document.getElementById('group-modal-error').textContent = '';

  const taken = projectToGroupMap(editingGroupId);
  const selected = new Set(existing ? existing.projects : []);
  const projects = allKnownProjects();
  const listEl = document.getElementById('modal-projects');
  if (!projects.length) {
    listEl.innerHTML = '<div class="proj-row muted">No projects found yet. Scan first.</div>';
  } else {
    listEl.innerHTML = projects.map(name => {
      const owner = taken[name];
      const isTaken = !!owner;
      const checked = selected.has(name) ? 'checked' : '';
      const disabled = isTaken ? 'disabled' : '';
      const tag = isTaken ? `<span class="taken-tag">in: ${esc(owner.name)}</span>` : '';
      const cls = isTaken ? 'proj-row disabled' : 'proj-row';
      return `<label class="${cls}">
        <input type="checkbox" value="${esc(name)}" ${checked} ${disabled} />
        <span>${esc(name)}</span>
        ${tag}
      </label>`;
    }).join('');
  }
  document.getElementById('group-modal').classList.add('open');
  setTimeout(() => document.getElementById('group-name-input').focus(), 0);
}

function closeGroupEditor() {
  document.getElementById('group-modal').classList.remove('open');
  editingGroupId = null;
}

function saveGroupFromEditor() {
  const name = document.getElementById('group-name-input').value.trim();
  const errEl = document.getElementById('group-modal-error');
  if (!name) { errEl.textContent = 'Group name is required.'; return; }
  const dup = projectGroups.find(g => g.name.toLowerCase() === name.toLowerCase() && g.id !== editingGroupId);
  if (dup) { errEl.textContent = 'A group with this name already exists.'; return; }
  const checks = document.querySelectorAll('#modal-projects input[type=checkbox]:not([disabled]):checked');
  const selected = Array.from(checks).map(c => c.value);
  if (editingGroupId) {
    const g = projectGroups.find(x => x.id === editingGroupId);
    if (g) { g.name = name; g.projects = selected; }
  } else {
    projectGroups.push({ id: genGroupId(), name, projects: selected });
  }
  saveGroups();
  closeGroupEditor();
  applyFilter();
}

function deleteGroup(id) {
  const g = projectGroups.find(x => x.id === id);
  if (!g) return;
  if (!confirm('Delete group "' + g.name + '"? Projects are not affected.')) return;
  projectGroups = projectGroups.filter(x => x.id !== id);
  saveGroups();
  applyFilter();
}

function exportGroupsCSV() {
  const header = ['Group', 'Project', 'Sessions', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost', 'Real Cost'];
  const rows = [];
  const idx = {};
  for (const p of lastByProject) idx[p.project] = p;
  const real = (x) => x._has_real ? x.real_cost.toFixed(4) : '';
  for (const g of projectGroups) {
    const t = lastByGroup.find(x => x.id === g.id);
    if (t) {
      rows.push([g.name, '(total)', t.sessions, t.turns, t.input, t.output, t.cache_read, t.cache_creation, t.cost.toFixed(4), real(t)]);
    }
    for (const name of g.projects) {
      const p = idx[name];
      if (p) {
        rows.push([g.name, name, p.sessions, p.turns, p.input, p.output, p.cache_read, p.cache_creation, p.cost.toFixed(4), real(p)]);
      } else {
        rows.push([g.name, name, 0, 0, 0, 0, 0, 0, '0.0000', '']);
      }
    }
  }
  downloadCSV('groups', header, rows);
}

function renderProjectCostTable(byProject) {
  const sorted = sortProjects(byProject);
  const shown = sorted.slice(0, projectLimit);
  document.getElementById('project-cost-body').innerHTML = shown.map(p => {
    const real = p._has_real
      ? `<span class="real-cost">${fmtCost(p.real_cost)}</span>`
      : `<span class="cost-na">n/a</span>`;
    return `<tr>
      <td>${esc(p.project)}</td>
      <td class="num">${p.sessions}</td>
      <td class="num">${fmt(p.turns)}</td>
      <td class="num">${fmt(p.input)}</td>
      <td class="num">${fmt(p.output)}</td>
      <td class="cost">${fmtCost(p.cost)}</td>
      <td>${real}</td>
    </tr>`;
  }).join('');
  renderTableToggle('project-cost-foot', sorted.length, projectLimit, 'lessProjectRows', 'moreProjectRows', 'exportProjectsCSV');
}

// ── Project+Branch cost table sorting ────────────────────────────────────
function setProjectBranchSort(col) {
  if (branchSortCol === col) {
    branchSortDir = branchSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    branchSortCol = col;
    branchSortDir = 'desc';
  }
  updateProjectBranchSortIcons();
  applyFilter();
}

function updateProjectBranchSortIcons() {
  document.querySelectorAll('[id^="pbsort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('pbsort-' + branchSortCol);
  if (icon) icon.textContent = branchSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjectBranch(rows) {
  return [...rows].sort((a, b) => {
    const pa = (a.project || '').toLowerCase();
    const pb = (b.project || '').toLowerCase();
    if (pa < pb) return -1;
    if (pa > pb) return 1;
    const av = a[branchSortCol] ?? 0;
    const bv = b[branchSortCol] ?? 0;
    if (av < bv) return branchSortDir === 'desc' ? 1 : -1;
    if (av > bv) return branchSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderProjectBranchCostTable(rows) {
  const sorted = sortProjectBranch(rows);
  const shown = sorted.slice(0, branchLimit);
  document.getElementById('project-branch-cost-body').innerHTML = shown.map(pb => {
    return `<tr>
      <td>${esc(pb.project)}</td>
      <td class="muted" style="font-family:monospace">${esc(pb.branch || '\u2014')}</td>
      <td class="num">${pb.sessions}</td>
      <td class="num">${fmt(pb.turns)}</td>
      <td class="num">${fmt(pb.input)}</td>
      <td class="num">${fmt(pb.output)}</td>
      <td class="cost">${fmtCost(pb.cost)}</td>
    </tr>`;
  }).join('');
  renderTableToggle('project-branch-cost-foot', sorted.length, branchLimit, 'lessBranchRows', 'moreBranchRows', 'exportProjectBranchCSV');
}

// ── CSV Export ────────────────────────────────────────────────────────────
function csvField(val) {
  const s = String(val);
  if (s.includes(',') || s.includes('"') || s.includes('\n')) {
    return '"' + s.replace(/"/g, '""') + '"';
  }
  return s;
}

function csvTimestamp() {
  const d = new Date();
  return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0')
    + '_' + String(d.getHours()).padStart(2,'0') + String(d.getMinutes()).padStart(2,'0');
}

function downloadCSV(reportType, header, rows) {
  const lines = [header.map(csvField).join(',')];
  for (const row of rows) {
    lines.push(row.map(csvField).join(','));
  }
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = reportType + '_' + csvTimestamp() + '.csv';
  a.click();
  URL.revokeObjectURL(a.href);
}

function exportModelCSV() {
  const header = ['Model', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = sortModels(lastByModel).map(m => {
    const cost = calcCost(m.model, m.input, m.output, m.cache_read, m.cache_creation);
    return [m.model, m.turns, m.input, m.output, m.cache_read, m.cache_creation, cost.toFixed(4)];
  });
  downloadCSV('cost_by_model', header, rows);
}

function exportSessionsCSV() {
  const header = ['Session', 'Project', 'Last Active', 'Duration (min)', 'Model', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = lastFilteredSessions.map(s => {
    const cost = calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    return [s.session_id, s.project, s.last, s.duration_min, s.model, s.turns, s.input, s.output, s.cache_read, s.cache_creation, cost.toFixed(4)];
  });
  downloadCSV('sessions', header, rows);
}

function exportProjectsCSV() {
  const header = ['Project', 'Sessions', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost', 'Real Cost'];
  const rows = lastByProject.map(p => {
    const real = p._has_real ? p.real_cost.toFixed(4) : '';
    return [p.project, p.sessions, p.turns, p.input, p.output, p.cache_read, p.cache_creation, p.cost.toFixed(4), real];
  });
  downloadCSV('projects', header, rows);
}

function exportProjectBranchCSV() {
  const header = ['Project', 'Branch', 'Sessions', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = lastByProjectBranch.map(pb => {
    return [pb.project, pb.branch, pb.sessions, pb.turns, pb.input, pb.output, pb.cache_read, pb.cache_creation, pb.cost.toFixed(4)];
  });
  downloadCSV('projects_by_branch', header, rows);
}

// ── Rescan ────────────────────────────────────────────────────────────────
// Incremental: picks up new activity, never removes existing history.
async function triggerRescan() {
  const btn = document.getElementById('rescan-btn');
  btn.disabled = true;
  btn.textContent = '\u21bb Scanning...';
  try {
    const resp = await fetch('/api/rescan', { method: 'POST' });
    const d = await resp.json();
    if (d.error) throw new Error(d.error);
    btn.textContent = '\u21bb Rescan (' + d.new + ' new, ' + d.updated + ' updated)';
    await loadData();
  } catch(e) {
    btn.textContent = '\u21bb Rescan (error)';
    console.error(e);
  }
  setTimeout(() => { btn.textContent = '\u21bb Rescan'; btn.disabled = false; }, 3000);
}

// Destructive: only the transcripts still on disk can be reconstructed, so
// spell out what's at risk before touching anything.
async function triggerRebuild() {
  const btn = document.getElementById('rebuild-btn');
  let status;
  try {
    const resp = await fetch('/api/scan-status');
    status = await resp.json();
  } catch(e) {
    console.error(e);
    alert('Could not read the database status, so the rebuild was cancelled.');
    return;
  }

  // Exact counts, not fmt()'s abbreviations \u2014 "26,746" lands where "26.7K" doesn't
  const n = v => (v || 0).toLocaleString();
  const missing = status.missing_source_files || 0;
  let warning = 'Rebuild the database from scratch?\n\n' +
    'Currently stored: ' + n(status.turns) + ' turns across ' + n(status.sessions) + ' sessions.\n';
  if (missing > 0) {
    warning += '\n\u26a0 ' + n(missing) + ' of ' + n(status.source_files) +
      ' source transcripts no longer exist on disk. Claude Code has pruned them, ' +
      'so any history that came only from those files CANNOT be rebuilt and will be lost.\n';
  } else {
    warning += '\nAll ' + n(status.source_files) + ' source transcripts are still on disk.\n';
  }
  warning += '\nA timestamped backup is saved next to the database first.\n\n' +
    'Only a rebuild fixes genuinely wrong data \u2014 for stale data, use Rescan instead.';

  if (!confirm(warning)) return;

  btn.disabled = true;
  btn.textContent = 'Rebuilding...';
  try {
    const resp = await fetch('/api/rebuild', { method: 'POST' });
    const d = await resp.json();
    if (d.error) throw new Error(d.error);
    btn.textContent = 'Rebuilt';
    await loadData();
    if (d.turns_lost > 0) {
      alert('Rebuild complete.\n\n' + n(d.turns_lost) + ' turns could not be reconstructed ' +
            '(their transcripts were already pruned).\n\nThe previous database was backed up to:\n' +
            d.backup);
    }
  } catch(e) {
    btn.textContent = 'Rebuild failed';
    console.error(e);
  }
  setTimeout(() => { btn.textContent = 'Rebuild\u2026'; btn.disabled = false; }, 3000);
}

// ── Data loading ───────────────────────────────────────────────────────────
async function loadData() {
  try {
    const resp = await fetch('/api/data');
    const d = await resp.json();
    if (d.error) {
      document.body.innerHTML = '<div style="padding:40px;color:#C74E39">' + esc(d.error) + '</div>';
      return;
    }
    const refreshNote = rangeIncludesToday(selectedRange) ? '<br>Auto-refresh in 30s' : '';
    document.getElementById('meta').innerHTML = 'Updated: ' + esc(d.generated_at) + refreshNote;

    const isFirstLoad = rawData === null;
    rawData = d;

    if (isFirstLoad) {
      // Restore range from URL, mark active button
      selectedRange = readURLRange();
      document.querySelectorAll('#range-buttons .range-btn').forEach(btn =>
        btn.classList.toggle('active', btn.dataset.range === selectedRange)
      );
      // Restore account selection and build its switcher
      selectedAccount = readURLAccount(d.all_accounts || []);
      buildAccountUI(d.all_accounts || []);
      // Mark default TZ button active
      document.querySelectorAll('.tz-btn').forEach(btn =>
        btn.classList.toggle('active', btn.dataset.tz === hourlyTZ)
      );
      // Build model filter (reads URL for model selection too)
      buildFilterUI(d.all_models);
      updateSortIcons();
      updateModelSortIcons();
      updateProjectSortIcons();
      updateProjectBranchSortIcons();
      renderPlanChip();
      renderInvoiceList();
      setBudgetView('week');
      refreshBudgetInputs();
      renderBudgetTable();
      if (!currentPlan && invoices.length === 0) {
        setTimeout(() => openPlanEditor(true), 400);
      }
    }

    applyFilter();
  } catch(e) {
    console.error(e);
  }
}

let autoRefreshTimer = null;
function scheduleAutoRefresh() {
  if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
  if (rangeIncludesToday(selectedRange)) {
    autoRefreshTimer = setInterval(loadData, 30000);
  }
}

loadData();
scheduleAutoRefresh();
</script>
</body>
</html>
"""


def find_icon_file():
    """Locate the extension's icon.svg across both run contexts.

    - Bundled in the .vsix: this file lives at ``python/dashboard.py`` and the
      icon is a sibling-of-parent at ``../resources/icon.svg``.
    - Standalone repo (``python cli.py dashboard``): this file is the repo-root
      ``dashboard.py`` and the icon is at ``vscode-extension/resources/icon.svg``.

    Returns the first existing path, or ``None`` so the /icon.svg route can 404
    gracefully (the header ``<img>`` then just renders empty alt text).
    """
    here = Path(__file__).resolve().parent
    for candidate in (
        here.parent / "resources" / "icon.svg",
        here / "vscode-extension" / "resources" / "icon.svg",
    ):
        if candidate.is_file():
            return candidate
    return None


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        # self.path includes the query string, but every URL the UI emits has
        # one (e.g. "/?range=all"); compare the bare path so bookmarkable
        # URLs don't fall through to 404.
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_TEMPLATE.encode("utf-8"))

        elif path == "/api/data":
            data = get_dashboard_data()
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/api/scan-status":
            # Feeds the rebuild confirmation prompt with real numbers
            self._send_json(scan_status(DB_PATH))

        elif path == "/icon.svg":
            icon = find_icon_file()
            if icon is None:
                self.send_response(404)
                self.end_headers()
                return
            body = icon.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_response(404)
            self.end_headers()

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        # /api/rescan is incremental and preserves history; /api/rebuild is the
        # destructive from-scratch path and takes a backup first.
        if path not in ("/api/rescan", "/api/rebuild"):
            self.send_response(404)
            self.end_headers()
            return

        try:
            result = run_scan(db_path=DB_PATH, rebuild=(path == "/api/rebuild"))
        except Exception as e:
            self._send_json({"error": "Scan failed: %s" % e}, status=500)
            return
        self._send_json(result)


def serve(host=None, port=None):
    host = host or os.environ.get("HOST", "localhost")
    port = port or int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"Dashboard running at http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    serve()
