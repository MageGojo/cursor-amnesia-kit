#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Session restore (session-restore) — read a chat's message bodies back from Cursor's local DB.

会话读回 —— 把某次对话的正文从 Cursor 本地库读回来。

Pairs with session-where.py: when you (the AI) have lost the thread (e.g. the user
just says "done"), use this to recover "what I last asked the user to do / where we
left off", so you don't answer off-topic.

Data paths (all verified against Cursor's SQLite store):
  session headers: globalStorage/state.vscdb -> ItemTable['composer.composerHeaders']
  message bodies : same DB, cursorDiskKV, key='bubbleId:<composerId>:<bubbleId>', value=JSON
      {"type":1|2,"text":"..."}   # 1=user, 2=assistant; rowid ~ chronological; empty text skipped

Speed: read sessions are cached to tmp/session-cache/<composerId>.json (merged msgs + max_rowid);
next time the same session only reads bubbles with a larger rowid -> first run ~seconds, then sub-second.
--no-cache forces a full re-read.

Usage:
  python3 session-restore.py --folder <proj> --which current --match-text "<current user msg>" --tail 25
  python3 session-restore.py --folder <proj> --which prev --tail 25   # the previous chat
  python3 session-restore.py --id <composerId> --tail 12
  python3 session-restore.py --folder <proj> --list
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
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
# local cache of read sessions (speed: next time only reads new bubbles incrementally)
CACHE_DIR = Path(__file__).resolve().parent.parent / "tmp" / "session-cache"


def _conn():
    if not GLOBAL_DB.exists():
        print(f"Cursor global DB not found: {GLOBAL_DB}", file=sys.stderr)
        sys.exit(2)
    return sqlite3.connect(f"file:{GLOBAL_DB}?mode=ro", uri=True, timeout=15)


def load_headers(con) -> list:
    row = con.execute(
        "SELECT value FROM ItemTable WHERE key='composer.composerHeaders'"
    ).fetchone()
    if not row:
        return []
    try:
        return json.loads(row[0]).get("allComposers", []) or []
    except Exception:
        return []


def composer_folder(h: dict):
    return ((h.get("workspaceIdentifier") or {}).get("uri") or {}).get("path")


def list_sessions(headers: list, folder: str | None) -> list:
    fp = str(Path(folder).resolve()) if folder else None
    out = [h for h in headers
           if h.get("composerId") and (fp is None or composer_folder(h) == fp)]
    out.sort(key=lambda h: h.get("lastUpdatedAt") or 0, reverse=True)
    return out


def _append_msg(msgs: list, role: str, text: str):
    """Merge consecutive same-role text bubbles."""
    if msgs and msgs[-1][0] == role:
        msgs[-1][1] += "\n\n" + text
    else:
        msgs.append([role, text])


def read_bubbles(con, cid: str, tail: int | None, use_cache: bool = True):
    """Read a session's (role, text) list; local cache + incremental by rowid."""
    msgs: list = []
    since_rowid = 0
    cf = CACHE_DIR / f"{cid}.json"
    if use_cache and cf.exists():
        try:
            c = json.loads(cf.read_text(encoding="utf-8"))
            msgs = [list(m) for m in c.get("messages", [])]
            since_rowid = int(c.get("max_rowid", 0))
        except Exception:
            msgs, since_rowid = [], 0

    # only bubbles newer than the cache watermark (first run since_rowid=0 == full)
    rows = con.execute(
        "SELECT rowid, value FROM cursorDiskKV "
        "WHERE key LIKE ? AND rowid > ? ORDER BY rowid",
        (f"bubbleId:{cid}:%", since_rowid),
    ).fetchall()

    max_rowid = since_rowid
    for rid, v in rows:
        if rid > max_rowid:
            max_rowid = rid
        try:
            b = json.loads(v)
        except Exception:
            continue
        text = (b.get("text") or "").strip()
        if not text:
            continue
        role = {1: "user", 2: "assistant"}.get(b.get("type"), f"type{b.get('type')}")
        _append_msg(msgs, role, text)

    if use_cache and rows:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cf.write_text(json.dumps({
                "composer_id": cid,
                "max_rowid": max_rowid,
                "messages": msgs,
                "cached_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    if tail and tail > 0:
        return msgs[-tail:]
    return msgs


def fmt_ts(ms):
    try:
        return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="minutes")
    except Exception:
        return str(ms)


def cmd_list(con, folder):
    sessions = list_sessions(load_headers(con), folder)
    if not sessions:
        print("(no sessions found; try without --folder, or pass the workspace root via --folder)")
        return
    print(f"sessions ({folder or 'all workspaces'}, {len(sessions)} total, newest first):\n")
    for i, h in enumerate(sessions[:25]):
        print(f"[{i}] {h.get('name', '(untitled)')}")
        print(f"     id      = {h['composerId']}")
        print(f"     updated = {fmt_ts(h.get('lastUpdatedAt'))}")
        if h.get("subtitle"):
            print(f"     subtitle= {h['subtitle']}")


def cmd_restore(con, cid, name, tail, use_cache=True):
    msgs = read_bubbles(con, cid, tail, use_cache=use_cache)
    print(f"# restored session: {name or '(untitled)'}  ({cid})")
    print(f"# segments: {len(msgs)}" + (f"  (last {tail} only)" if tail else ""))
    print()
    if not msgs:
        print("(this session has no readable text bubbles)")
        return
    role_label = {"user": "USER", "assistant": "ASSISTANT"}
    for role, text in msgs:
        print(f"**{role_label.get(role, role)}:** {text}")
        print()


def locate_current(folder, match_text):
    """Call session-where.py to precisely locate the current session (fingerprint anti mix-up)."""
    import subprocess
    where = Path(__file__).with_name("session-where.py")
    cmd = [sys.executable or "python3", str(where), "--json"]
    if folder:
        cmd += ["--folder", folder]
    if match_text:
        cmd += ["--match-text", match_text]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout or "{}")
    except Exception as e:
        return {"ok": False, "error": str(e)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Session restore: read chat bodies back from Cursor's local DB")
    ap.add_argument("--folder", help="workspace root (filter/select sessions)")
    ap.add_argument("--id", help="explicit composerId")
    ap.add_argument("--which", choices=["current", "prev", "latest"], default="current",
                    help="without --id: current=current session (default, fingerprint anti mix-up), prev=previous, latest=most recently active (may mix up)")
    ap.add_argument("--match-text", dest="match_text", default=None,
                    help="current user message (used for fingerprint locate when --which current; strongly recommended)")
    ap.add_argument("--tail", type=int, default=None, help="only the last N segments")
    ap.add_argument("--no-cache", dest="no_cache", action="store_true",
                    help="disable session cache, force full read")
    ap.add_argument("--list", action="store_true", help="list this workspace's sessions")
    args = ap.parse_args(argv)

    con = _conn()
    try:
        if args.list:
            cmd_list(con, args.folder)
            return 0

        cid, name = args.id, None
        if cid:
            for h in load_headers(con):
                if h.get("composerId") == cid:
                    name = h.get("name")
                    break
        elif args.which == "current":
            loc = locate_current(args.folder, args.match_text)
            if not loc.get("ok"):
                print(f"(failed to locate current session: {loc.get('error')})", file=sys.stderr)
                return 2
            cid = loc["current_session_id"]
            if loc.get("confidence") == "low":
                print(f"# ! low-confidence locate ({loc.get('method')}): {loc.get('warning')}",
                      file=sys.stderr)
            for h in load_headers(con):
                if h.get("composerId") == cid:
                    name = h.get("name")
                    break
        else:
            sessions = list_sessions(load_headers(con), args.folder)
            if not sessions:
                print("(no sessions found; pass the workspace root via --folder, or --id)", file=sys.stderr)
                return 2
            idx = 0 if args.which == "latest" else min(1, len(sessions) - 1)
            cid = sessions[idx]["composerId"]
            name = sessions[idx].get("name")

        cmd_restore(con, cid, name, args.tail, use_cache=not args.no_cache)
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
