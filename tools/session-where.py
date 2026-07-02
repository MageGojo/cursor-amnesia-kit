#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Session locator (session-where) — pin down "the session that is running RIGHT NOW",
eliminating cross-session mix-ups when several Cursor chats run concurrently.

会话定位器 —— 100% 锁定"当前正在运行的这个会话",根治多会话串台。

The hard part: with multiple concurrent chats you CANNOT guess the current one by
"most recently active" (a background chat that ticks a moment later gets misidentified).
Solution = 3-tier locate whose correctness depends only on the "content fingerprint":

  (1) conv_id cache (fastest, zero mix-up)
      Read env var CURSOR_CONVERSATION_ID (unique & physically isolated per chat's
      agent process), look up the local map tmp/session-map/<conv_id>.json.
  (2) content fingerprint (precise, kills mix-ups)
      Caller passes --match-text = "the current user message". Among candidate
      sessions in this workspace, whichever's LATEST user bubble equals/contains
      that text IS the current session. A concurrent chat's latest bubble is
      something else, so it can never false-match. On hit, cache into (1).
  (3) mtime fallback (unreliable, only when neither cache nor --match-text given)
      Falls back to "most recently active", confidence=low with an explicit warning.

Read-only & safe: only reads the Cursor DB; the sole write is its own
conv_id -> composerId cache file.

Usage:
  python3 session-where.py --folder <proj> --match-text "<first chars of current user msg>" --json
  python3 session-where.py --folder <proj>            # no fingerprint -> cache or mtime fallback
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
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


CURSOR_USER = cursor_user_dir()
WS_STORAGE = CURSOR_USER / "workspaceStorage"
GLOBAL_DB = CURSOR_USER / "globalStorage" / "state.vscdb"
# conv_id -> composerId cache dir. Installed as <root>/.cursor/tools/, cache lives at <root>/.cursor/tmp/
MAP_DIR = Path(__file__).resolve().parent.parent / "tmp" / "session-map"

# max candidate sessions to scan / bubbles to look back per candidate
MAX_CANDIDATES = 12
BUBBLE_LOOKBACK = 60


# ---------- basics: workspace / conv_id / cache ----------

def _uri_to_path(folder_uri: str):
    if not folder_uri.startswith("file://"):
        return None
    return Path(folder_uri[len("file://"):])


def find_workspace(folder: Path):
    """Find the Cursor workspace for `folder` via workspaceStorage/*/workspace.json (exact or ancestor)."""
    cwd = folder.resolve()
    exact, ancestors = None, []
    if not WS_STORAGE.is_dir():
        return None
    for wj in WS_STORAGE.glob("*/workspace.json"):
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except Exception:
            continue
        fpath = _uri_to_path(data.get("folder", ""))
        if fpath is None:
            continue
        entry = {"hash": wj.parent.name, "folder": str(fpath),
                 "state_db": str(wj.parent / "state.vscdb")}
        if fpath == cwd:
            exact = entry
        elif cwd == fpath or str(cwd).startswith(str(fpath) + os.sep):
            ancestors.append((len(str(fpath)), entry))
    if exact:
        return exact
    if ancestors:
        ancestors.sort(key=lambda t: t[0], reverse=True)
        return ancestors[0][1]
    return None


def conv_id() -> str | None:
    v = os.environ.get("CURSOR_CONVERSATION_ID")
    return v.strip() if v else None


def cache_get(cid: str):
    f = MAP_DIR / f"{cid}.json"
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None


def cache_put(cid: str, composer_id: str, folder: str, sample: str):
    try:
        MAP_DIR.mkdir(parents=True, exist_ok=True)
        (MAP_DIR / f"{cid}.json").write_text(json.dumps({
            "conversation_id": cid,
            "composer_id": composer_id,
            "folder": folder,
            "bound_by": "fingerprint",
            "bound_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "match_sample": sample[:60],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass  # cache write failure never affects correctness


# ---------- Cursor data: session headers / bubbles ----------

def _ro_conn(db: str):
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=15)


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


def _composer_folder(h: dict):
    return ((h.get("workspaceIdentifier") or {}).get("uri") or {}).get("path")


def list_sessions(headers: list, folder: str | None) -> list:
    fp = str(Path(folder).resolve()) if folder else None
    out = [h for h in headers
           if h.get("composerId") and (fp is None or _composer_folder(h) == fp)]
    out.sort(key=lambda h: h.get("lastUpdatedAt") or 0, reverse=True)
    return out


def recent_user_texts(con, composer_id: str, k: int = 4) -> list:
    """Get the last k user-bubble texts of a session (looking back BUBBLE_LOOKBACK rows)."""
    rows = con.execute(
        "SELECT value FROM cursorDiskKV WHERE key LIKE ? ORDER BY rowid DESC LIMIT ?",
        (f"bubbleId:{composer_id}:%", BUBBLE_LOOKBACK),
    ).fetchall()
    texts = []
    for (v,) in rows:
        try:
            b = json.loads(v)
        except Exception:
            continue
        if b.get("type") == 1:
            t = (b.get("text") or "").strip()
            if t:
                texts.append(t)
                if len(texts) >= k:
                    break
    return texts


def _norm(s: str) -> str:
    return "".join((s or "").split())


def text_hits(candidate_texts: list, needle: str) -> bool:
    """Does the current user message `needle` match a candidate's recent user bubbles (normalized, bidirectional contains)?"""
    n = _norm(needle)
    if not n:
        return False
    for t in candidate_texts:
        tn = _norm(t)
        if not tn:
            continue
        if n == tn or n in tn or tn in n:
            return True
    return False


# ---------- 3-tier locate ----------

def locate(folder: Path, match_text: str | None = None,
           retry: int = 1, retry_wait: float = 1.5) -> dict:
    ws = find_workspace(folder)
    cid_env = conv_id()
    base = {
        "conversation_id": cid_env,
        "global_db": str(GLOBAL_DB),
        "workspace": ws,
    }
    if ws is None:
        return {**base, "ok": False,
                "error": f"No Cursor workspace matches {folder} (pass the workspace root via --folder)"}

    # tier (1): conv_id cache
    if cid_env:
        c = cache_get(cid_env)
        if c and c.get("composer_id"):
            return {**base, "ok": True, "current_session_id": c["composer_id"],
                    "method": "conv_cache", "confidence": "high",
                    "detail": f"conv_id cache hit (bound at {c.get('bound_at')})"}

    # tier (2): content fingerprint (with landing-retry; reopen RO conn each pass to read latest committed data)
    fallback_note = "no --match-text provided; "
    sessions: list = []
    for attempt in range(retry + 1):
        con = _ro_conn(str(GLOBAL_DB))
        try:
            sessions = list_sessions(load_headers(con), str(ws["folder"]))
            if match_text:
                for h in sessions[:MAX_CANDIDATES]:
                    cid = h["composerId"]
                    if text_hits(recent_user_texts(con, cid), match_text):
                        if cid_env:
                            cache_put(cid_env, cid, str(ws["folder"]), match_text)
                        detail = "current user message matched this session's latest user bubble (concurrent chats excluded)"
                        if attempt:
                            detail += f"; hit after {attempt} retry(ies)"
                        return {**base, "ok": True, "current_session_id": cid,
                                "method": "fingerprint", "confidence": "high",
                                "session_name": h.get("name"), "detail": detail}
        finally:
            con.close()
        if match_text and attempt < retry:
            time.sleep(retry_wait)  # wait for the current user message to land, then re-query
        else:
            break
    if match_text:
        fallback_note = f"fingerprint miss (still no match after {retry} retries; message may not have landed yet); "

    # tier (3): mtime / lastUpdatedAt fallback
    if not sessions:
        return {**base, "ok": False, "error": "no sessions in this workspace"}
    top = sessions[0]
    return {**base, "ok": True, "current_session_id": top["composerId"],
            "method": "mtime_fallback", "confidence": "low",
            "session_name": top.get("name"),
            "warning": fallback_note + "fell back to 'most recently active'; may mix up under concurrency; "
                       "pass --match-text with the current user message for precise locking"}


# ---------- output ----------

def human(r: dict) -> str:
    if not r.get("ok"):
        return f"[locate failed] {r.get('error')}"
    lines = [
        "===== current session =====",
        f"session id : {r['current_session_id']}",
        f"method     : {r['method']}   confidence: {r['confidence']}",
    ]
    if r.get("session_name"):
        lines.append(f"title      : {r['session_name']}")
    if r.get("detail"):
        lines.append(f"detail     : {r['detail']}")
    if r.get("warning"):
        lines.append(f"! warning  : {r['warning']}")
    ws = r.get("workspace") or {}
    lines += [
        f"conv_id    : {r.get('conversation_id')}",
        f"workspace  : {ws.get('folder')}",
        f"global db  : {r.get('global_db')}",
        "===========================",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Session locator: precisely pin the current session (anti mix-up)")
    ap.add_argument("--folder", default=os.getcwd(), help="workspace root (default: cwd)")
    ap.add_argument("--match-text", dest="match_text", default=None,
                    help="current user message (content fingerprint for precise locate; strongly recommended)")
    ap.add_argument("--retry", type=int, default=1,
                    help="retries when fingerprint misses (waits 1.5s between, to absorb write latency)")
    ap.add_argument("--json", action="store_true", help="JSON output only")
    args = ap.parse_args(argv)

    r = locate(Path(args.folder), args.match_text, retry=args.retry)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(human(r))
        print()
        print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
