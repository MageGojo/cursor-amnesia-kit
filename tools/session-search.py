#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cross-session search (session-search) — find a keyword across ALL past chat bodies.

跨会话搜索 —— 在所有历史对话的正文里按关键词找。
Answers "where did we discuss X before / which chat had that plan".

Full-scans bubble bodies in globalStorage/state.vscdb -> cursorDiskKV (value LIKE).
A large DB can be slow to full-scan, so a hard timeout (--timeout, default 25s) stops
on time and returns what it found instead of hanging. Expand a hit with
session-restore.py --id <composerId>.

Usage:
  python3 session-search.py "keyword"                        # all workspaces
  python3 session-search.py "keyword" --folder <proj>        # a single workspace
  python3 session-search.py "keyword" --limit 20 --timeout 30
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path


def cursor_user_dir() -> Path:
    """Locate Cursor's `User` data dir across platforms (override via CURSOR_USER_DIR)."""
    env = os.environ.get("CURSOR_USER_DIR")
    if env:
        return Path(env).expanduser()
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Cursor" / "User"
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Cursor" / "User"
    return home / ".config" / "Cursor" / "User"


GLOBAL_DB = cursor_user_dir() / "globalStorage" / "state.vscdb"


def _conn():
    if not GLOBAL_DB.exists():
        print(f"Cursor global DB not found: {GLOBAL_DB}", file=sys.stderr)
        sys.exit(2)
    return sqlite3.connect(f"file:{GLOBAL_DB}?mode=ro", uri=True, timeout=15)


def load_headers(con) -> dict:
    """composerId -> header (with name / workspace)."""
    row = con.execute(
        "SELECT value FROM ItemTable WHERE key='composer.composerHeaders'"
    ).fetchone()
    if not row:
        return {}
    try:
        arr = json.loads(row[0]).get("allComposers", []) or []
    except Exception:
        return {}
    return {h["composerId"]: h for h in arr if h.get("composerId")}


def composer_folder(h: dict):
    return ((h.get("workspaceIdentifier") or {}).get("uri") or {}).get("path")


def snippet(text: str, kw: str, ctx: int = 40) -> str:
    i = text.find(kw)
    if i < 0:
        return text[:ctx * 2].replace("\n", " ")
    a = max(0, i - ctx)
    b = min(len(text), i + len(kw) + ctx)
    s = text[a:b].replace("\n", " ").replace("\r", " ")
    return ("..." if a > 0 else "") + s + ("..." if b < len(text) else "")


def search(kw: str, folder: str | None, limit: int, timeout: float):
    con = _conn()
    hmap = load_headers(con)
    fp = str(Path(folder).resolve()) if folder else None

    results = []
    seen_cid = {}
    start = time.time()

    def guard():
        return 1 if (time.time() - start) > timeout else 0

    con.set_progress_handler(guard, 20000)
    truncated = False
    try:
        cur = con.execute(
            "SELECT key, value FROM cursorDiskKV "
            "WHERE key LIKE 'bubbleId:%' AND value LIKE ?",
            (f"%{kw}%",),
        )
        for key, v in cur:
            parts = key.split(":", 2)
            cid = parts[1] if len(parts) >= 3 else None
            h = hmap.get(cid)
            if fp is not None:  # restrict to a workspace
                if not h or composer_folder(h) != fp:
                    continue
            try:
                b = json.loads(v)
            except Exception:
                continue
            text = b.get("text") or ""
            if kw not in text:  # exclude matches in non-body fields
                continue
            role = {1: "user", 2: "assistant"}.get(b.get("type"), "?")
            results.append({
                "composer_id": cid,
                "name": (h or {}).get("name", "(untitled)"),
                "role": role,
                "snippet": snippet(text, kw),
            })
            seen_cid[cid] = seen_cid.get(cid, 0) + 1
            if len(results) >= limit:
                break
    except sqlite3.OperationalError:
        truncated = True  # interrupted by hard timeout
    finally:
        con.set_progress_handler(None, 20000)
        con.close()

    return results, seen_cid, truncated, time.time() - start


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cross-session search over past chat bodies")
    ap.add_argument("query", help="keyword to search")
    ap.add_argument("--folder", help="search within a single workspace only")
    ap.add_argument("--limit", type=int, default=20, help="max results (default 20)")
    ap.add_argument("--timeout", type=float, default=25.0, help="hard timeout seconds (default 25)")
    ap.add_argument("--json", action="store_true", help="JSON output only")
    args = ap.parse_args(argv)

    results, by_cid, truncated, elapsed = search(
        args.query, args.folder, args.limit, args.timeout)

    if args.json:
        print(json.dumps({
            "query": args.query, "count": len(results),
            "truncated": truncated, "elapsed_sec": round(elapsed, 1),
            "results": results,
        }, ensure_ascii=False, indent=2))
        return 0

    print(f'search "{args.query}": {len(results)} hits across '
          f'{len(by_cid)} sessions, {elapsed:.1f}s'
          + (" (timed out, results may be partial)" if truncated else ""))
    print()
    for r in results:
        print(f"[{r['name']}] ({(r['composer_id'] or '?')[:8]}) {r['role']}: {r['snippet']}")
    if results:
        print()
        print("-> expand a session: python3 tools/session-restore.py --id <composerId> --tail 40")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
