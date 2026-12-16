# Copyright (c) iGroup.
# All rights reserved.
"""本机 Cursor 会话生命周期只读观察。

@author Kai
@date 2026/12/16 15:45
@description 只提取轮次开始和结束，不保存助手回复或工具输入。
当前会话写在 .grok/agent-host-daemon/projects，旧会话仍可能留在
.cursor/projects 或状态库。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from .core import TZ


# 助手已经写出收尾句后，文件再静默这么久才视为本轮结束。
# 工具还在调用时不使用这段静默，避免把长命令误记成完成。
QUIET_SECONDS = 20


def cursor_log_roots():
    """本机 Cursor 会话日志的候选根目录。

    @return 旧目录在前，当前代理目录在后
    @author Kai
    @date 2026/12/16 15:45
    """
    home = Path.home()
    # 12 月 3 日之后的新会话不再写入 .cursor/projects。
    return [
        home / ".cursor" / "projects",
        home / ".grok" / "agent-host-daemon" / "projects",
    ]


def cursor_state_database():
    """定位 Cursor 全局状态库。

    @return 状态库路径；未安装时返回空
    @author Kai
    @date 2026/11/20 10:12
    """
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    path = Path(appdata) / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    return path if path.exists() else None


def read_cursor_read_state(path):
    """只读取会话是否未读，不读取标题和正文。

    @param path 状态库路径
    @return 已知会话和未读会话；结构不明时返回空
    @author Kai
    @date 2026/11/20 10:12
    """
    try:
        with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1) as db:
            rows = db.execute("SELECT composerId, value FROM composerHeaders").fetchall()
    except (OSError, sqlite3.Error):
        return None
    known, unread = set(), set()
    for composer_id, raw in rows:
        if not isinstance(composer_id, str) or not isinstance(raw, str):
            continue
        try:
            header = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(header, dict) or not isinstance(header.get("hasUnreadMessages"), bool):
            continue
        known.add(composer_id)
        if header["hasUnreadMessages"]:
            unread.add(composer_id)
    if not known:
        return None
    return known, unread


class LocalCursor:
    """增量读取当天仍在更新的 Cursor 会话日志。

    @author Kai
    @date 2026/12/16 15:45
    @description 日志不是稳定公共协议。显式 turn_ended 优先；
    没有结束记录时，只在收尾句静默后记完成，失败和中断仍不猜测。
    """

    def __init__(self, root=None, state_db=None):
        """初始化观察游标。

        @param root 可选的单一会话根目录，测试用来隔离真实日志
        @param state_db 可选的已读状态库
        @author Kai
        @date 2026/12/16 15:45
        """
        # 显式根目录只看这一处；默认同时看旧目录和当前代理目录。
        self.roots = [Path(root)] if root else cursor_log_roots()
        self.root = self.roots[0]
        # 已读状态来自 Cursor 会话表，测试可替换为临时库。
        self.state_db = state_db
        # 文件偏移和轮次只留在内存，重启后靠事件编号去重。
        self.positions = {}
        self.turns = {}
        # 已发现的今日会话，避免两秒轮询反复遍历全部项目。
        self.recent_files = set()
        self.last_discovery = 0.0
        # 状态库会话的上次签名；没变化时不再读气泡正文。
        self.composer_seen = {}

    def poll(self, store):
        """提取今天仍在写入的会话轮次。

        @param store 看板独立状态库
        @author Kai
        @date 2026/11/20 09:25
        """
        if time.monotonic() - self.last_discovery >= 30 or not self.last_discovery:
            self.recent_files = self._discover()
            self.last_discovery = time.monotonic()
        # 已写入的摘要如果还带着日志时间戳，回头重读这一会话并换成正文。
        self._rewind_wrapped(store)
        for path in list(self.recent_files):
            try:
                self._read(path, store)
            except (OSError, ValueError, TypeError, KeyError):
                # 单个会话暂不可读时保留其他会话，不伪造结果。
                continue
        # 更早一批会话只留在状态库，新代理目录没有对应日志时仍从这里补。
        self._poll_composers(store)
        self.sync_read_state(store)

    def _poll_composers(self, store):
        """从状态库读取今天仍在更新、且没有日志文件的会话。

        @param store 看板独立状态库
        @author Kai
        @date 2026/11/20 13:34
        """
        path = self.state_db or cursor_state_database()
        if not path or not Path(path).exists():
            return
        midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        since_ms = int(midnight.timestamp() * 1000)
        try:
            with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1) as db:
                rows = db.execute(
                    "SELECT composerId, value FROM composerHeaders "
                    "WHERE lastUpdatedAt >= ? AND IFNULL(isSubagent, 0) = 0",
                    (since_ms,),
                ).fetchall()
                for composer_id, raw in rows:
                    self._read_composer(db, store, composer_id, raw)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            # 状态库正被 Cursor 写入时跳过这一轮，不把任务标成失败。
            return

    def _read_composer(self, db, store, composer_id, raw):
        """把一个会话头和用户气泡收成轮次。

        @param db 只读状态库连接
        @param store 看板独立状态库
        @param composer_id 会话标识
        @param raw 会话头 JSON
        @author Kai
        @date 2026/11/20 13:34
        """
        if not isinstance(composer_id, str) or not isinstance(raw, str):
            return
        # 已经有日志文件的会话继续走文件增量，避免同一轮记两次。
        if self._transcript_exists(composer_id):
            return
        try:
            header = json.loads(raw)
        except ValueError:
            return
        if not isinstance(header, dict):
            return
        signature = (
            header.get("lastUpdatedAt"),
            header.get("conversationCheckpointLastUpdatedAt"),
            header.get("unfinishedRunAt"),
            header.get("hasUnreadMessages"),
        )
        if self.composer_seen.get(composer_id) == signature:
            return
        # 空草稿没有用户轮次；签名不变时下一轮不再查气泡。
        if header.get("isDraft") is True:
            self.composer_seen[composer_id] = signature
            return
        turns = self._user_turns(db, composer_id)
        if not turns:
            self.composer_seen[composer_id] = signature
            return
        running = isinstance(header.get("unfinishedRunAt"), (int, float)) and header["unfinishedRunAt"] > 0
        title = "Cursor · " + self._header_project(header)
        events = []
        for index, (stamp, excerpt) in enumerate(turns, start=1):
            state = "running" if running and index == len(turns) else "completed"
            if state == "completed":
                stamp = max(stamp, self._header_time(header))
            # 同一秒结束的多轮也要让最后一轮排在前面。
            stamp = stamp + timedelta(milliseconds=index)
            event = self._event(composer_id, index, state, title, excerpt)
            event["occurred_at"] = stamp.isoformat()
            events.append(event)
        for event in events:
            store.ingest(event)
            self._replace_wrapped_excerpt(store, event)
        self.composer_seen[composer_id] = signature

    def _transcript_exists(self, composer_id):
        """判断这个会话是否仍由日志文件负责。

        @param composer_id 会话标识
        @return 存在对应 jsonl 时为真
        @author Kai
        @date 2026/11/20 13:34
        """
        pattern = f"*/agent-transcripts/{composer_id}/{composer_id}.jsonl"
        return any(root.exists() and any(root.glob(pattern)) for root in self.roots)

    def _header_project(self, header):
        """从会话头取出项目目录名。

        @param header 会话头
        @return 项目名称
        @author Kai
        @date 2026/11/20 13:34
        """
        location = header.get("agentLocation") if isinstance(header.get("agentLocation"), dict) else {}
        environment = location.get("environment") if isinstance(location.get("environment"), dict) else {}
        uri = environment.get("uri") if isinstance(environment.get("uri"), dict) else {}
        folder = uri.get("fsPath") if isinstance(uri.get("fsPath"), str) else ""
        name = Path(folder).name.strip() if folder else ""
        return (name or "Cursor")[:80]

    def _header_time(self, header):
        """取会话头上较新的更新时间，用来盖过进行中的时间戳。

        @param header 会话头
        @return 更新时间；没有时返回当前时间
        @author Kai
        @date 2026/11/20 13:34
        """
        for name in ("conversationCheckpointLastUpdatedAt", "lastUpdatedAt"):
            value = header.get(name)
            if isinstance(value, (int, float)) and value > 0:
                return datetime.fromtimestamp(value / 1000, TZ)
        return datetime.now(TZ)

    def _user_turns(self, db, composer_id):
        """只读取用户气泡，助手回复和工具结果留在库里。

        @param db 只读状态库连接
        @param composer_id 会话标识
        @return 按时间排列的轮次时间和请求摘要
        @author Kai
        @date 2026/11/20 13:34
        """
        prefix = f"bubbleId:{composer_id}:"
        end = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        keys = [
            key for (key,) in db.execute(
                "SELECT key FROM cursorDiskKV WHERE key >= ? AND key < ?",
                (prefix, end),
            ) if isinstance(key, str) and "/" not in key
        ]
        turns = []
        for key in keys:
            row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (key,)).fetchone()
            if not row or not isinstance(row[0], str):
                continue
            try:
                bubble = json.loads(row[0])
            except ValueError:
                continue
            if not isinstance(bubble, dict) or bubble.get("type") != 1:
                continue
            excerpt = self._visible_request(str(bubble.get("text") or ""))[:100]
            if not excerpt:
                continue
            turns.append((self._bubble_time(bubble), excerpt))
        turns.sort(key=lambda item: item[0])
        return turns

    def _bubble_time(self, bubble):
        """读取用户气泡的发生时间。

        @param bubble 用户气泡
        @return 带时区的时间
        @author Kai
        @date 2026/11/20 13:34
        """
        started = bubble.get("startedAtMs")
        if isinstance(started, (int, float)) and started > 0:
            return datetime.fromtimestamp(started / 1000, TZ)
        created = bubble.get("createdAt")
        if isinstance(created, str):
            try:
                parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=TZ)
                return parsed.astimezone(TZ)
        return datetime.now(TZ)

    def sync_read_state(self, store):
        """已读的完成任务在短暂等待后自动收起。

        @param store 看板独立状态库
        @author Kai
        @date 2026/11/20 10:12
        """
        path = self.state_db or cursor_state_database()
        if not path:
            return
        state = read_cursor_read_state(path)
        # 没有明确的未读字段时不把任务当成已读。
        if not state:
            return
        known, unread = state
        for task in store.snapshot()["agents"]:
            if task.get("source") != "local-cursor-log" or task.get("state") != "completed" or task.get("viewed"):
                continue
            try:
                finished = datetime.fromisoformat(str(task.get("occurred_at", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if finished.tzinfo is None:
                continue
            age = (datetime.now(TZ) - finished.astimezone(TZ)).total_seconds()
            thread = str(task.get("task_id", "")).split(":", 1)[0]
            if age >= 15 and thread in known and thread not in unread:
                store.review(task["event_id"])

    def _discover(self):
        """找出今天修改过的主会话文件。

        @return 会话日志路径集合
        @author Kai
        @date 2026/11/20 09:25
        """
        discovered = set()
        midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        for root in self.roots:
            if not root.exists():
                continue
            for candidate in root.rglob("*.jsonl"):
                # 子代理是主会话内部步骤，不单独占一条任务。
                if "subagents" in candidate.parts or candidate.stem != candidate.parent.name:
                    continue
                try:
                    if candidate.stat().st_mtime >= midnight:
                        discovered.add(candidate)
                except OSError:
                    continue
        return discovered

    def _read(self, path, store):
        """增量消费一个会话文件。

        @param path 会话日志
        @param store 看板独立状态库
        @author Kai
        @date 2026/11/20 09:25
        """
        offset, thread, index, opened, closing, generation = self.positions.get(str(path), (0, None, 0, False, False, 0))
        if path.stat().st_size < offset:
            offset, thread, index, opened, closing, generation = 0, None, 0, False, False, 0
        thread = thread or path.stem
        title = "Cursor · " + self._project_name(path)
        events = []
        excerpt = ""
        with path.open("rb") as stream:
            stream.seek(offset)
            while True:
                start = stream.tell()
                line = stream.readline()
                if not line or not line.endswith(b"\n"):
                    stream.seek(start)
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                user_text = self._user_excerpt(record)
                if user_text is not None:
                    # 用户发出下一句时，上一轮已经结束，不必再等静默。
                    if opened and index:
                        events.append(self._event(thread, index, "completed", title, excerpt, generation))
                    index += 1
                    opened = True
                    closing = False
                    generation = 0
                    excerpt = user_text or excerpt
                    events.append(self._event(thread, index, "running", title, excerpt))
                    continue
                closed = self._assistant_closing(record)
                if closed is not None:
                    # 静默收尾之后又写出新回复，说明这一轮还没结束，重新标回进行中。
                    if not opened and generation:
                        opened = True
                        events.append(self._event(thread, index, "running", title, excerpt, generation))
                    if opened:
                        closing = closed
                    continue
                if record.get("type") != "turn_ended" or not opened:
                    continue
                state = self._terminal_state(record)
                if not state:
                    continue
                opened = False
                closing = False
                generation = 0
                events.append(self._event(thread, index, state, title, excerpt))
            offset = stream.tell()
        if opened and closing and index and self._quiet_enough(path):
            # 新日志没有 turn_ended；收尾句落盘后不再追加，才把这一轮记成完成。
            events.append(self._event(thread, index, "completed", title, excerpt, generation))
            opened = False
            closing = False
            generation += 1
        self.positions[str(path)] = (offset, thread, index, opened, closing, generation)
        self._stamp(events)
        for event in events:
            store.ingest(event)
            self._replace_wrapped_excerpt(store, event)

    def _project_name(self, path):
        """取会话所属项目目录名。

        @param path 会话日志
        @return 项目名称
        @author Kai
        @date 2026/11/20 09:25
        """
        try:
            return path.parents[2].name[:80]
        except IndexError:
            return path.stem[:12]

    def _user_excerpt(self, record):
        """提取用户本轮短请求；助手和工具内容直接丢弃。

        @param record 一行日志
        @return 最多一百字的请求；不是用户消息时返回 None
        @author Kai
        @date 2026/11/20 09:25
        """
        if record.get("role") != "user":
            return None
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        content = message.get("content")
        texts = []
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    texts.append(item["text"])
        elif isinstance(content, str):
            texts.append(content)
        text = re.sub(r"\s+", " ", " ".join(texts)).strip()
        return self._visible_request(text)[:100]

    def _visible_request(self, text):
        """去掉日志包在请求外面的时间戳和查询标签。

        @param text 用户消息原文
        @return 可见请求
        @author Kai
        @date 2026/11/20 09:40
        """
        cleaned = re.sub(r"<timestamp\b[^>]*>.*?</timestamp>", " ", text, flags=re.IGNORECASE | re.DOTALL)
        wrapped = re.search(r"<user_query\b[^>]*>\s*(.*?)\s*</user_query>", cleaned, flags=re.IGNORECASE | re.DOTALL)
        cleaned = wrapped.group(1) if wrapped else re.sub(r"</?user_query\b[^>]*>", " ", cleaned, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", cleaned).strip()

    def _rewind_wrapped(self, store):
        """让仍显示时间戳标签的会话从头再读一遍。

        @param store 看板独立状态库
        @author Kai
        @date 2026/11/20 09:40
        """
        threads = set()
        try:
            with store.connect() as db:
                for _, encoded in db.execute("SELECT id, payload FROM tasks"):
                    task = json.loads(encoded)
                    excerpt = str(task.get("request_excerpt") or "")
                    if task.get("tool") == "Cursor" and ("<timestamp" in excerpt.lower() or "<user_query" in excerpt.lower()):
                        threads.add(str(task.get("task_id", "")).split(":", 1)[0])
        except (OSError, ValueError, TypeError):
            return
        if not threads:
            return
        for path in self.recent_files:
            if path.stem in threads:
                self.positions.pop(str(path), None)

    def _replace_wrapped_excerpt(self, store, event):
        """用去掉标签后的请求替换已经保存的时间戳摘要。

        @param store 看板独立状态库
        @param event 本轮事件
        @author Kai
        @date 2026/11/20 09:40
        """
        excerpt = event.get("request_excerpt") or ""
        if not excerpt:
            return
        key = event["tool"] + ":" + event["task_id"]
        try:
            with store.connect() as db:
                row = db.execute("SELECT payload FROM tasks WHERE id=?", (key,)).fetchone()
                if not row:
                    return
                task = json.loads(row[0])
                current = str(task.get("request_excerpt") or "")
                if current == excerpt or ("<timestamp" not in current.lower() and "<user_query" not in current.lower()):
                    return
                task["request_excerpt"] = excerpt
                db.execute("UPDATE tasks SET payload=? WHERE id=?", (json.dumps(task, ensure_ascii=False), key))
        except (OSError, ValueError, TypeError):
            return

    def _assistant_closing(self, record):
        """判断助手这条记录是不是不含工具调用的收尾。

        @param record 一行日志
        @return 收尾为真，仍在调用工具为假，不是助手记录时返回空
        @author Kai
        @date 2026/12/16 15:45
        """
        if record.get("role") != "assistant":
            return None
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        content = message.get("content")
        if not isinstance(content, list):
            return False
        # 只看记录类型，不把回复正文带出日志文件。
        has_text = False
        has_tool = False
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                has_tool = True
            elif item.get("type") == "text" and str(item.get("text") or "").strip():
                has_text = True
        return has_text and not has_tool

    def _quiet_enough(self, path):
        """文件已经停止追加，才允许把收尾句当成完成。

        @param path 会话日志
        @return 静默达到阈值时为真
        @author Kai
        @date 2026/12/16 15:45
        """
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return False
        return age >= QUIET_SECONDS

    def _terminal_state(self, record):
        """把明确的结束状态映射到看板状态。

        @param record turn_ended 记录
        @return 看板状态；无法判断时返回空
        @author Kai
        @date 2026/11/20 09:25
        """
        status = record.get("status")
        if status == "success":
            return "completed"
        if status != "error":
            return None
        error = str(record.get("error") or "").lower()
        if any(word in error for word in ("abort", "stopped", "cancel")):
            return "interrupted"
        return "failed"

    def _event(self, thread, turn, state, title, excerpt, generation=0):
        """组装一条不含回复正文的生命周期事件。

        @param thread 会话标识
        @param turn 本文件内的轮次序号
        @param state 看板状态
        @param title 项目标题
        @param excerpt 用户请求短摘要
        @param generation 同一轮被重新打开后的序号，避免和上一次完成事件撞号
        @return 统一事件
        @author Kai
        @date 2026/12/16 15:45
        """
        summary = {"running": "正在处理任务", "completed": "本轮执行已结束", "failed": "本轮执行失败", "interrupted": "本轮执行已中断"}[state]
        event_id = f"cursor:{thread}:{turn}:{state}"
        # 第一次进入监听仍用原编号；静默收尾后又继续写，才加上序号。
        if generation:
            event_id = f"{event_id}:{generation}"
        event = {
            "event_id": event_id,
            "task_id": f"{thread}:{turn}",
            "tool": "Cursor",
            "title": title[:160],
            "state": state,
            "source": "local-cursor-log",
            "confidence": "observed-lifecycle",
            "summary": summary,
            "reason": "",
        }
        if excerpt:
            event["request_excerpt"] = excerpt
        return event

    def _stamp(self, events):
        """按读取顺序给同一批新事件分配递增时间。

        @param events 本轮新读到的事件
        @author Kai
        @date 2026/11/20 09:25
        """
        if not events:
            return
        # 日志行本身没有时间戳；用读取时刻保证后发生的轮次能覆盖先前状态。
        end = datetime.now(TZ)
        start = end - timedelta(seconds=len(events) - 1)
        for offset, event in enumerate(events):
            event["occurred_at"] = (start + timedelta(seconds=offset)).isoformat()
