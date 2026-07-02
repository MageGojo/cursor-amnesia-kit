#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Session-memory MCP server — dependency-free, hand-written stdio JSON-RPC.

会话记忆 MCP server —— 零依赖手写 stdio JSON-RPC。

Exposes the three CLI tools as MCP tools so the AI can call them directly
(amnesia self-heal / anti mix-up / search history) without typing shell commands:
  - session_where   : precisely locate the "current session" (pass match_text = current user msg, anti mix-up)
  - session_restore : read a session's bodies back (default current, fingerprint anti mix-up)
  - session_search  : keyword search across all past chats

Register in .cursor/mcp.json:
  "session-memory": { "command": "python3",
                      "args": ["<abs path>/.cursor/tools/session-mcp.py"] }
Restart Cursor to take effect.

Transport: MCP stdio = newline-delimited JSON-RPC. Only protocol messages go to stdout; logs go to stderr.
"""
import json
import subprocess
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
PY = sys.executable or "python3"

TOOLS = [
    {
        "name": "session_where",
        "description": (
            "Locate the id/address of 'the session running RIGHT NOW'; safe under concurrent chats. "
            "Strongly recommend passing match_text = the user's current message (a raw snippet) "
            "so the content fingerprint pins this exact session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "workspace root absolute path"},
                "match_text": {"type": "string", "description": "current user message (fingerprint anti mix-up)"},
            },
        },
    },
    {
        "name": "session_restore",
        "description": (
            "Read a chat's bodies back (user/assistant). Use it after losing the thread to recover "
            "'what I last asked the user to do, where we left off'. Default which=current (fingerprint "
            "locate of the current session, anti mix-up); also pass match_text = current user msg; "
            "or which=prev (previous chat) or id=specific session. tail limits to the last N segments."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "workspace root absolute path"},
                "id": {"type": "string", "description": "specific composerId (optional)"},
                "which": {"type": "string", "enum": ["current", "prev", "latest"],
                          "description": "default current"},
                "match_text": {"type": "string", "description": "current user msg (anti mix-up when which=current)"},
                "tail": {"type": "integer", "description": "last N segments only"},
            },
        },
    },
    {
        "name": "session_search",
        "description": "Keyword search across all past chat bodies; answers 'where did we discuss X before'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "keyword"},
                "folder": {"type": "string", "description": "search within a single workspace (optional)"},
                "limit": {"type": "integer", "description": "max results"},
            },
            "required": ["query"],
        },
    },
]


def _run(script: str, args: list):
    cmd = [PY, str(TOOLS_DIR / script)] + args
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        out = (p.stdout or "").strip()
        if p.returncode != 0 and not out:
            return (p.stderr or "").strip() or f"exit code {p.returncode}", True
        return out or (p.stderr or "").strip() or "(empty)", False
    except Exception as e:
        return f"failed to call {script}: {e}", True


def _opt(args: list, flag: str, val):
    if val is not None and val != "":
        args += [flag, str(val)]


def handle_call(name: str, a: dict):
    if name == "session_where":
        args = ["--json"]
        _opt(args, "--folder", a.get("folder"))
        _opt(args, "--match-text", a.get("match_text"))
        return _run("session-where.py", args)
    if name == "session_restore":
        args = []
        _opt(args, "--folder", a.get("folder"))
        _opt(args, "--id", a.get("id"))
        _opt(args, "--which", a.get("which"))
        _opt(args, "--match-text", a.get("match_text"))
        _opt(args, "--tail", a.get("tail"))
        return _run("session-restore.py", args)
    if name == "session_search":
        args = [str(a.get("query", ""))]
        _opt(args, "--folder", a.get("folder"))
        _opt(args, "--limit", a.get("limit"))
        return _run("session-search.py", args)
    return f"unknown tool: {name}", True


def send(obj: dict):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id")
        method = msg.get("method")

        if method == "initialize":
            pv = (msg.get("params") or {}).get("protocolVersion", "2024-11-05")
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "session-memory", "version": "1.0.0"},
            }})
        elif method in ("notifications/initialized", "initialized"):
            pass  # notification, no response needed
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = msg.get("params") or {}
            text, is_err = handle_call(p.get("name"), p.get("arguments") or {})
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}], "isError": is_err}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
