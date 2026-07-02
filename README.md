# Cursor Amnesia Kit

**Stop your Cursor AI from forgetting, re-answering the wrong chat, and redoing work it already finished.**

*[中文说明见下方](#中文说明)*

Long Cursor conversations get compressed, new chats start with no history, and the agent process can die mid-task. The result is a coding agent that "loses the thread": it answers off-topic, mixes up which chat you're in, or redoes work a previous run already completed.

This kit is a small, dependency-free set of **rules + tools** that attacks the problem from two angles:

1. **Recall** — read the real conversation back from Cursor's local database, and pin the *exact* session you're in even when several chats run concurrently.
2. **Reconcile** — treat code / git / artifacts as the single source of truth, so a resumed agent never trusts a stale progress note and never redoes finished work.

---

## The core idea

### 1. Content-fingerprint session locate (kills cross-session mix-ups)

Cursor stores every chat's message bodies in a local SQLite DB. When the agent is confused, the naive fix is "read back the most recently active chat" — but that's **wrong under concurrency**: if you have several chats open, a background one that ticked a moment ago wins by timestamp, and you restore *the wrong chat's memory*.

`session-where.py` locates the current session with a **3-tier** strategy whose correctness depends only on tier 2:

| Tier | Signal | Reliability |
|------|--------|-------------|
| 1 | `conv_id` cache (`CURSOR_CONVERSATION_ID` env, unique per chat process) | fast, exact |
| 2 | **content fingerprint**: which session's *latest user bubble* equals/contains the current user message | precise, kills mix-ups |
| 3 | mtime fallback ("most recently active") | unreliable, flagged `low` + warning |

A concurrent chat's latest bubble is something else, so it can **never** false-match. This is the piece you won't find in most "AI memory" projects.

### 2. Reconcile-first, verifiable progress (kills redone work)

The failure mode: the agent does work, then records progress. If it dies *between* those two steps, the progress note is stale — and the next agent redoes (or reverts) finished work.

The fix is a discipline encoded in the rules:

- **Code / git / artifacts are the judge; the progress table is only a hint.** On resume, always `git status` / `git log` / `git diff` and check real files *before* acting.
- **Verifiable progress entries** — each task carries acceptance criteria + artifact paths + a `done@<commit>` marker, not just a checkbox, so "is it done?" becomes a checkable question.
- **Write-ahead + small commits** — mark a task "in progress" *before* starting, and `git commit` after each verifiable step, so `git log` itself is the truth of "what changed" and a crash loses at most one small step.

---

## What's inside

```
cursor-amnesia-kit/
├── tools/
│   ├── session-where.py     # locate the current session (fingerprint anti mix-up)
│   ├── session-restore.py   # read a chat's bodies back from the local DB
│   ├── session-search.py    # keyword search across all past chats
│   └── session-mcp.py       # expose all three as MCP tools (zero-dependency stdio JSON-RPC)
├── rules/
│   ├── session-continuation.mdc  # when/how to recall + reconcile before continuing
│   └── progress-reconcile.mdc    # reconcile-first verifiable progress + git discipline
└── install.sh               # copy rules + tools into a target project's .cursor/
```

The tools are pure Python 3 standard library — no `pip install` needed. They open Cursor's DB **read-only**; the only thing they ever write is their own small cache under `.cursor/tmp/`.

---

## Install

Requires **Python 3.8+** and **Cursor**. Cross-platform (macOS / Windows / Linux); the tools auto-detect Cursor's data dir, or you can override it with the `CURSOR_USER_DIR` env var.

### Option A — installer (recommended)

```bash
git clone https://github.com/MageGojo/cursor-amnesia-kit.git
cd cursor-amnesia-kit
./install.sh /path/to/your/project
```

This copies `tools/` → `<project>/.cursor/tools/` and `rules/` → `<project>/.cursor/rules/`.

### Option B — manual

Copy `tools/*.py` into your project's `.cursor/tools/` and `rules/*.mdc` into `.cursor/rules/`. (Rules with `alwaysApply: true` are picked up automatically by Cursor.)

### Optional — register the MCP server

Add to your project's `.cursor/mcp.json` so the agent can call the tools directly instead of shelling out:

```json
{
  "mcpServers": {
    "session-memory": {
      "command": "python3",
      "args": ["<abs-path-to-project>/.cursor/tools/session-mcp.py"]
    }
  }
}
```

Restart Cursor to take effect.

---

## Usage (what the agent runs)

```bash
# Recall the current chat before answering a vague "done"/"still broken"/"continue"
python3 .cursor/tools/session-restore.py --folder "$(pwd)" --match-text "<first chars of user's message>" --tail 25

# Just check which session got locked, and how reliably
python3 .cursor/tools/session-where.py --folder "$(pwd)" --match-text "<user's message>" --json

# Previous chat / list all chats / a specific one
python3 .cursor/tools/session-restore.py --folder "$(pwd)" --which prev --tail 25
python3 .cursor/tools/session-restore.py --folder "$(pwd)" --list
python3 .cursor/tools/session-restore.py --id <composerId> --tail 40

# Search every past chat for a keyword
python3 .cursor/tools/session-search.py "that caching plan" --folder "$(pwd)"
```

The `rules/` files tell the agent *when* to do this (a vague confirmation, a reference to the past, a risk of answering off-topic) and to **reconcile against git before continuing**.

---

## Caveats (read this)

- **It reads Cursor's private local DB.** Schema keys used: `ItemTable['composer.composerHeaders']` and `cursorDiskKV` (`bubbleId:*`). A Cursor update can change this and break the tools; if restore returns empty, that's the first thing to check. Tested against Cursor's current SQLite layout on macOS.
- **The recall path is a fallback, not the primary defense.** The most robust layer is the reconcile-first discipline: an up-to-date progress table + git as the source of truth. Recall exists for when even that isn't enough.
- **Effectiveness depends on the model actually following the rules.** These are prompt-level rules, not hard enforcement.

---

## 中文说明

**让 Cursor 的 AI 别再失忆、别再串台答错对话、别再重复做已经做完的活。**

Cursor 长对话会被压缩、新对话没有历史、agent 进程还可能中途崩溃,于是编码 AI 经常"断片":答非所问、搞混你在哪个会话、或者把上一轮已经做完的工作重做一遍。

这个工具包用一组**零依赖的规则 + 工具**从两头治它:

### 一、内容指纹定位会话(根治多会话串台)

Cursor 把每个对话的正文都存在本地 SQLite 里。AI 一失忆,最朴素的做法是"读回最近活动的那个对话"——但**并发时这是错的**:你同时开了好几个会话,后台某个刚动过的会按时间戳胜出,于是你读回的是**别的对话的记忆**。

`session-where.py` 用**三级定位**,正确性只依赖第 2 级:

1. **conv_id 缓存**:环境变量 `CURSOR_CONVERSATION_ID`(每个会话进程独有)命中直接得会话 id;
2. **内容指纹**:哪个会话的*最新 user 气泡*等于/包含"用户当前这条消息",哪个就是当前会话——并发的别的会话不会有你这条消息,**绝不误判**;
3. **mtime 兜底**:只有前两级都没有时才退回"最近活动会话",并标 `low` + 警告。

这一招是大多数"AI 记忆"项目里没有的。

### 二、对账优先 + 可验收进度表(根治重复劳动)

失败场景:AI 先干活、后记进度。如果**恰好断在这两步之间**,进度就是旧的,下一个 AI 会重做甚至推翻已完成的工作。

规则里固化的解法:

- **代码 / git / 产物是裁判,进度表只是线索**:接手前先 `git status`/`git log`/`git diff` 加实际文件对账,再动手;
- **可验收进度条目**:每个任务带验收标准 + 产物路径 + `已完成@<commit>`,而不是只打勾,让"做完没"变成可检验的问题;
- **写前日志 + 小步提交**:动手前先标"进行中",每完成一个可验收步骤就 `git commit`,让 `git log` 本身成为"改了什么"的真相,一次断话最多丢一小步。

### 安装

需要 Python 3.8+ 和 Cursor,跨平台(自动探测 Cursor 数据目录,或用 `CURSOR_USER_DIR` 覆盖):

```bash
git clone https://github.com/MageGojo/cursor-amnesia-kit.git
cd cursor-amnesia-kit
./install.sh /path/to/your/project     # 把 tools/ 和 rules/ 装进项目的 .cursor/
```

工具是纯 Python 标准库,**只读** Cursor 库、绝不改数据,唯一写入是自己在 `.cursor/tmp/` 下的小缓存。

### 注意事项

- 它**读的是 Cursor 私有本地库**(`composer.composerHeaders` 与 `cursorDiskKV` 的 `bubbleId:*`)。Cursor 升级改了结构就可能失效;读回为空时先查这里。
- **读回是兜底,不是主力**。最稳的是"对账优先"这套纪律:实时更新的进度表 + git 当真相。读回是留给连这都不够用时的。
- 规则是 prompt 级约束,**效果取决于模型是否照做**,不是强制执行。

---

## License

[MIT](LICENSE)
