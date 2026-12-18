# Copyright (c) iGroup.
# All rights reserved.
"""Desk Hub 核心验收。@author Kai @date 2026/10/23 15:51 @description 验证真实状态、去重、重启和授权边界。"""

import base64
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta

import pytest

# 测试使用独立临时数据，不污染用户实际任务。
os.environ["DESK_HUB_DATA"] = tempfile.mkdtemp()
os.environ["DESK_HUB_TOKEN"] = "test-token"
os.environ["DESK_HUB_CURSOR_ROOT"] = tempfile.mkdtemp()
os.environ["DESK_HUB_CURSOR_QUOTA"] = "off"
from fastapi.testclient import TestClient
from desk_hub.core import Store, TZ, attendance
from desk_hub.server import app
from desk_hub.adapter import convert
from desk_hub import cursor_quota
from desk_hub.cursor_quota import normalize_cursor_usage, session_cookie
from desk_hub.server import enabled_providers, visible_tasks
from desk_hub.local_codex import LocalCodex
from desk_hub.local_cursor import LocalCursor, cursor_log_roots, read_cursor_read_state


def test_dashboard_assets_stay_available_after_startup_files_disappear(tmp_path, monkeypatch):
    """验证临时目录里的首页与脚本消失后，登录前仍可读取两项资源。

    @param tmp_path 模拟单文件程序的解包目录
    @param monkeypatch 临时切换静态资源目录
    @author Kai
    @date 2026/12/17 17:38
    """
    from desk_hub import server

    page = tmp_path / "static" / "index.html"
    script = tmp_path / "static" / "vendor" / "hls.light.min.js"
    script.parent.mkdir(parents=True)
    with_page = b"<!doctype html><title>Desk Hub</title>"
    with_script = b"window.Hls = {};"
    page.write_bytes(with_page)
    script.write_bytes(with_script)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    with TestClient(app) as client:
        page.unlink()
        script.unlink()
        for url, content, media_type in (
            ("/", with_page, "text/html"),
            ("/assets/hls.light.min.js", with_script, "text/javascript"),
        ):
            response = client.get(url)
            assert response.status_code == 200
            assert response.content == content
            assert response.headers["content-type"].startswith(media_type)


def test_cursor_refresh_uses_decrypted_access_token(tmp_path, monkeypatch):
    """验证 Cursor 加密会话可刷新额度，且缓存不包含访问凭据。

    @param tmp_path 隔离的 Cursor 状态库和看板缓存目录
    @param monkeypatch 替换 Windows 密钥读取和网络查询
    @author Kai
    @date 2026/11/24 17:00
    """
    crypto = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead")
    key = crypto.AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    token = "synthetic-cursor-access"
    ciphertext = crypto.AESGCM(key).encrypt(nonce, token.encode(), None)
    stored = cursor_quota.SAFE_STORAGE_PREFIX + "v1:" + base64.b64encode(b"v10" + nonce + ciphertext).decode()
    database = tmp_path / "User" / "globalStorage" / "state.vscdb"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO ItemTable VALUES (?, ?)", ("cursorAuth/accessToken", stored))
    (tmp_path / "Local State").write_text(
        json.dumps({"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPI-test").decode()}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cursor_quota.sys, "platform", "win32")
    monkeypatch.setattr(cursor_quota, "state_database", lambda: database)
    monkeypatch.setattr(cursor_quota, "_windows_storage_key", lambda encrypted_key: key)
    # 只有解密后的访问令牌才能匹配模拟额度接口。
    monkeypatch.setattr(
        cursor_quota,
        "fetch_usage",
        lambda access_token, user_id: ({"isUnlimited": True}, None) if access_token == token else ({}, None),
    )
    cache = tmp_path / "cursor-quota.json"
    quota = cursor_quota.CursorQuota(cache)
    quota.refresh()

    assert quota.status == "ok"
    assert quota.snapshot["limits"][0]["remaining_percent"] == 100
    assert token not in cache.read_text(encoding="utf-8")
    assert stored not in cache.read_text(encoding="utf-8")


def test_local_codex_incremental(tmp_path):
    """真实日志事件增量读取且不保存正文。@param tmp_path 测试目录 @author Kai @date 2026/10/23 16:07"""
    folder = tmp_path / datetime.now().strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    path = folder / "session.jsonl"
    records = [{"type": "session_meta", "payload": {"id": "thread"}}, {"type": "event_msg", "timestamp": "2026-10-23T08:00:00Z", "payload": {"type": "task_started", "turn_id": "turn", "message": "private-content"}}]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
    store = Store(tmp_path / "observer.db")
    observer = LocalCodex(tmp_path)
    observer.poll(store)
    observer.poll(store)
    assert len(store.snapshot()["events"]) == 1
    assert store.snapshot()["agents"][0]["state"] == "running"
    assert "private-content" not in json.dumps(store.snapshot())


def test_persistence_dedupe_and_order(tmp_path):
    """重复及延迟事件不重复提醒或覆盖新状态。@param tmp_path 临时目录 @author Kai @date 2026/10/23 15:51"""
    path = tmp_path / "hub.db"
    store = Store(path)
    event = dict(event_id="1", task_id="t", tool="custom", state="waiting_user", occurred_at="2026-10-23T10:00:00+08:00")
    assert store.ingest(event)
    assert not store.ingest(event)
    assert store.ingest({**event, "event_id": "2"})
    assert sum(e["notify"] for e in store.snapshot()["events"]) == 1
    store.ingest({**event, "event_id": "3", "state": "completed", "occurred_at": "2026-10-23T11:00:00+08:00"})
    store.ingest({**event, "event_id": "4", "state": "running"})
    assert Store(path).snapshot()["agents"][0]["state"] == "completed"
    assert sum(e["notify"] for e in store.snapshot()["events"]) == 2


def test_attendance_unknown_stale_and_out(tmp_path):
    """缺失、过期及早退真实记录均不会变成正常状态。@param tmp_path 临时目录 @author Kai @date 2026/10/23 15:51"""
    assert attendance(tmp_path)["workday"] is None
    payload = dict(ok=True, date="2000-01-01", in_time="08:30", target_time="17:30", latest_out="16:00", status="未满应出勤 9h")
    path = tmp_path / "status.json"
    path.write_text(json.dumps(payload))
    assert not attendance(tmp_path)["ok"]
    payload["date"] = datetime.now(TZ).date().isoformat()
    path.write_text(json.dumps(payload))
    result = attendance(tmp_path)
    assert result["ok"] and result["latest_out"] and result["verified_status"] == "未满应出勤 9h"


def test_api_and_websocket():
    """检查 API 认证和首帧授权推送。@author Kai @date 2026/10/23 15:51"""
    with TestClient(app) as client:
        assert client.get("/api/dashboard").status_code == 401
        assert client.get("/api/dashboard", headers={"Authorization": "Bearer test-token"}).status_code == 200
        event = dict(event_id="http-1", task_id="http-run", tool="custom", state="waiting_user", occurred_at="2026-10-23T10:00:00+08:00")
        headers = {"Authorization": "Bearer test-token"}
        assert client.post("/api/agents/events", json=event).status_code == 401
        assert client.post("/api/agents/events", json=event, headers=headers).json()["accepted"]
        assert not client.post("/api/agents/events", json=event, headers=headers).json()["accepted"]
        assert client.post("/api/agents/events", json={**event, "state": "stopped"}, headers=headers).status_code == 422
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"token": "test-token"})
            message = ws.receive_json()
            assert message["type"] == "snapshot"
            # @author Kai @date 2026/10/26 10:27：实时采集会加入其他任务，断言测试任务而非列表首项。
            assert next(task for task in message["data"]["agents"] if task["task_id"] == "http-run")["state"] == "waiting_user"


def test_adapter_no_false_success():
    """停止不等于成功，未知事件不伪造进度。@author Kai @date 2026/10/23 15:51"""
    assert convert("cursor", {"hook_event_name": "stop", "conversation_id": "c", "status": "aborted"})["state"] == "interrupted"
    assert convert("cursor", {"hook_event_name": "other", "conversation_id": "c"}) is None
    assert convert("codex", {"method": "turn/completed", "params": {"threadId": "t", "turn": {"status": "failed", "id": "r"}}})["state"] == "failed"


def test_question_keeps_waiting(tmp_path):
    """结构化提问在本轮结束后仍需用户回答。@param tmp_path 临时目录 @author Kai @date 2026/10/23 16:57"""
    folder = tmp_path / datetime.now().strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    rows = [
        {"type": "session_meta", "payload": {"id": "question-thread"}},
        {"type": "event_msg", "timestamp": "2026-10-23T08:00:00Z", "payload": {"type": "task_started", "turn_id": "turn"}},
        {"type": "response_item", "timestamp": "2026-10-23T08:00:01Z", "payload": {"type": "function_call", "name": "functions.request_user_input_async", "call_id": "q1", "arguments": json.dumps({"questions": [{"title": "要打包哪个？"}]})}},
        {"type": "event_msg", "timestamp": "2026-10-23T08:00:02Z", "payload": {"type": "task_complete", "turn_id": "turn"}},
    ]
    (folder / "q.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    store = Store(tmp_path / "q.db")
    observer = LocalCodex(tmp_path)
    observer.poll(store)
    task = store.snapshot()["agents"][0]
    assert task["state"] == "waiting_user"
    assert task["reason"] == "要打包哪个？"
    # 回答后同一轮能够继续执行并最终完成，不能永久留在待确认状态。
    with (folder / "q.jsonl").open("a") as stream:
        for row in [
            {"type": "response_item", "timestamp": "2026-10-23T08:00:03Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<send_user_message_question_reply>两个都打包</send_user_message_question_reply>"}]}},
            {"type": "event_msg", "timestamp": "2026-10-23T08:00:04Z", "payload": {"type": "task_complete", "turn_id": "turn"}},
        ]:
            stream.write(json.dumps(row) + "\n")
    observer.poll(store)
    assert store.snapshot()["agents"][0]["state"] == "completed"


def test_old_session_updated_today(tmp_path):
    """旧日期会话今天继续执行也应被采集。@param tmp_path 临时目录 @author Kai @date 2026/10/26 11:32"""
    folder = tmp_path / "2020/01/01"
    folder.mkdir(parents=True)
    rows = [
        {"type": "session_meta", "payload": {"id": "old-thread"}},
        {"type": "event_msg", "timestamp": datetime.now(TZ).isoformat(), "payload": {"type": "task_started", "turn_id": "today-turn"}},
    ]
    (folder / "old.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    store = Store(tmp_path / "cross-day.db")
    LocalCodex(tmp_path).poll(store)
    assert store.snapshot()["agents"][0]["task_id"] == "old-thread:today-turn"
    assert store.snapshot()["agents"][0]["state"] == "running"


def test_local_cursor_turn_and_abort(tmp_path):
    """Cursor 主会话按轮次采集，中断和助手正文都不记成成功。@param tmp_path 临时目录 @author Kai @date 2026/11/20 09:25"""
    folder = tmp_path / "demo-project" / "agent-transcripts" / "conversation"
    folder.mkdir(parents=True)
    path = folder / "conversation.jsonl"
    rows = [
        {"role": "user", "message": {"content": [{"type": "text", "text": "把看板接上"}]}},
        {"role": "assistant", "message": {"content": [{"type": "text", "text": "SECRET-ASSISTANT"}]}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    store = Store(tmp_path / "cursor.db")
    observer = LocalCursor(tmp_path, state_db=tmp_path / "absent.vscdb")
    observer.poll(store)
    observer.poll(store)
    task = store.snapshot()["agents"][0]
    assert task["state"] == "running"
    assert task["tool"] == "Cursor"
    assert task["request_excerpt"] == "把看板接上"
    assert len(store.snapshot()["events"]) == 1
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "turn_ended", "status": "error", "error": "user_stopped_generation"}) + "\n")
    observer.poll(store)
    assert store.snapshot()["agents"][0]["state"] == "interrupted"
    assert "SECRET-ASSISTANT" not in json.dumps(store.snapshot(), ensure_ascii=False)


def _cursor_transcript(root, thread, rows):
    """写一份当前代理使用的会话日志。@param root 会话根 @param thread 会话标识 @param rows 日志行 @return 日志路径 @author Kai @date 2026/12/16 15:45"""
    folder = root / "demo-project" / "agent-transcripts" / thread
    folder.mkdir(parents=True)
    path = folder / f"{thread}.jsonl"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    return path


def _cursor_user(text):
    """组装一条用户请求。@param text 请求正文 @return 日志记录 @author Kai @date 2026/12/16 15:45"""
    return {"role": "user", "message": {"content": [{"type": "text", "text": f"<user_query>\n{text}\n</user_query>"}]}}


def _cursor_assistant(text=None, tool=False):
    """组装一条助手记录，正文只用于确认监听不会把它存进看板。@param text 回复 @param tool 是否仍在调用工具 @return 日志记录 @author Kai @date 2026/12/16 15:45"""
    content = []
    if text:
        content.append({"type": "text", "text": text})
    if tool:
        content.append({"type": "tool_use", "name": "Shell", "input": {}})
    return {"role": "assistant", "message": {"content": content}}


def test_cursor_quiet_closing_finishes_turn(tmp_path):
    """新日志没有 turn_ended 时，收尾句静默后记完成，工具调用中保持进行中。

    @param tmp_path 临时目录
    @author Kai
    @date 2026/12/16 15:45
    """
    root = tmp_path / "projects"
    running = _cursor_transcript(root, "live", [_cursor_user("先看代码"), _cursor_assistant("SECRET-LIVE", tool=True)])
    finished = _cursor_transcript(root, "done", [_cursor_user("把新目录接上"), _cursor_assistant("SECRET-DONE")])
    fresh = _cursor_transcript(root, "fresh", [_cursor_user("还在写"), _cursor_assistant("SECRET-FRESH")])
    old = time.time() - 30
    os.utime(running, (old, old))
    os.utime(finished, (old, old))
    store = Store(tmp_path / "cursor.db")
    observer = LocalCursor(root, state_db=tmp_path / "absent.vscdb")
    observer.poll(store)
    tasks = {task["request_excerpt"]: task["state"] for task in store.snapshot()["agents"]}
    assert tasks == {"先看代码": "running", "把新目录接上": "completed", "还在写": "running"}
    dumped = json.dumps(store.snapshot(), ensure_ascii=False)
    assert "SECRET-LIVE" not in dumped and "SECRET-DONE" not in dumped and "SECRET-FRESH" not in dumped
    # 文件静默后再读一轮，刚才还在收尾的任务转为完成。
    os.utime(fresh, (old, old))
    observer.poll(store)
    tasks = {task["request_excerpt"]: task["state"] for task in store.snapshot()["agents"]}
    assert tasks["还在写"] == "completed"


def test_cursor_next_query_closes_previous_turn(tmp_path):
    """同一会话的下一句请求会结束上一轮，即使文件仍在写入。

    @param tmp_path 临时目录
    @author Kai
    @date 2026/12/16 15:45
    """
    root = tmp_path / "projects"
    _cursor_transcript(root, "conversation", [
        _cursor_user("第一句"),
        _cursor_assistant("中间回复"),
        _cursor_user("第二句"),
    ])
    store = Store(tmp_path / "turns.db")
    LocalCursor(root, state_db=tmp_path / "absent.vscdb").poll(store)
    tasks = {task["request_excerpt"]: task["state"] for task in store.snapshot()["agents"]}
    assert tasks == {"第一句": "completed", "第二句": "running"}
    assert "中间回复" not in json.dumps(store.snapshot(), ensure_ascii=False)


def test_cursor_resumes_after_quiet_close(tmp_path):
    """静默收尾后如果又写出工具调用，任务回到进行中。

    @param tmp_path 临时目录
    @author Kai
    @date 2026/12/16 15:45
    """
    root = tmp_path / "projects"
    path = _cursor_transcript(root, "conversation", [_cursor_user("继续做"), _cursor_assistant("SECRET-FIRST")])
    old = time.time() - 30
    os.utime(path, (old, old))
    store = Store(tmp_path / "resume.db")
    observer = LocalCursor(root, state_db=tmp_path / "absent.vscdb")
    observer.poll(store)
    assert store.snapshot()["agents"][0]["state"] == "completed"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_cursor_assistant(tool=True), ensure_ascii=False) + "\n")
    observer.poll(store)
    assert store.snapshot()["agents"][0]["state"] == "running"
    assert store.snapshot()["agents"][0]["request_excerpt"] == "继续做"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_cursor_assistant("SECRET-SECOND"), ensure_ascii=False) + "\n")
    os.utime(path, (old, old))
    observer.poll(store)
    assert store.snapshot()["agents"][0]["state"] == "completed"
    assert "SECRET-FIRST" not in json.dumps(store.snapshot(), ensure_ascii=False)
    assert "SECRET-SECOND" not in json.dumps(store.snapshot(), ensure_ascii=False)


def test_cursor_log_roots_cover_agent_host(tmp_path, monkeypatch):
    """默认同时监听旧目录和当前代理目录。@param tmp_path 临时目录 @param monkeypatch 替换本机根目录 @author Kai @date 2026/12/16 15:45"""
    names = {path.as_posix().lower() for path in cursor_log_roots()}
    assert any(path.endswith("/.cursor/projects") for path in names)
    assert any(path.endswith("/.grok/agent-host-daemon/projects") for path in names)
    legacy = tmp_path / "legacy"
    current = tmp_path / "agent-host"
    _cursor_transcript(legacy, "old-chat", [_cursor_user("旧目录")])
    _cursor_transcript(current, "new-chat", [_cursor_user("新目录")])
    monkeypatch.setattr("desk_hub.local_cursor.cursor_log_roots", lambda: [legacy, current])
    store = Store(tmp_path / "roots.db")
    LocalCursor(state_db=tmp_path / "absent.vscdb").poll(store)
    assert {task["request_excerpt"] for task in store.snapshot()["agents"]} == {"旧目录", "新目录"}


def test_cursor_state_database_turns(tmp_path):
    """没有 jsonl 的新会话从状态库采集，助手正文不入库。@param tmp_path 临时目录 @author Kai @date 2026/11/20 13:34"""
    database = tmp_path / "state.vscdb"
    started = int((datetime.now(TZ) - timedelta(seconds=5)).timestamp() * 1000)
    checkpoint = int(datetime.now(TZ).timestamp() * 1000)
    live = {
        "unfinishedRunAt": started, "lastUpdatedAt": started, "conversationCheckpointLastUpdatedAt": checkpoint,
        "isDraft": False, "hasUnreadMessages": True,
        "agentLocation": {"environment": {"uri": {"fsPath": "D:\\Code\\Demo"}}},
    }
    done = {
        "lastUpdatedAt": checkpoint, "conversationCheckpointLastUpdatedAt": checkpoint,
        "isDraft": False, "hasUnreadMessages": True,
        "agentLocation": {"environment": {"uri": {"fsPath": "D:\\Code\\Demo"}}},
    }
    filed = {"lastUpdatedAt": checkpoint, "isDraft": False, "hasUnreadMessages": True}
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, lastUpdatedAt INTEGER, isSubagent INTEGER, value TEXT)")
        db.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO composerHeaders VALUES (?,?,?,?)", ("live-chat", started, 0, json.dumps(live)))
        db.execute("INSERT INTO composerHeaders VALUES (?,?,?,?)", ("done-chat", checkpoint, 0, json.dumps(done)))
        db.execute("INSERT INTO composerHeaders VALUES (?,?,?,?)", ("file-chat", checkpoint, 0, json.dumps(filed)))
        db.execute("INSERT INTO composerHeaders VALUES (?,?,?,?)", ("child-chat", checkpoint, 1, json.dumps(done)))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:live-chat:user", json.dumps({"type": 1, "text": "把状态库里的任务接上", "startedAtMs": started})))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:live-chat:user/s:1", json.dumps({"type": 2, "text": "SECRET-ASSISTANT"})))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:done-chat:first", json.dumps({"type": 1, "text": "第一轮", "startedAtMs": started - 2000})))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:done-chat:second", json.dumps({"type": 1, "text": "第二轮", "startedAtMs": started})))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:file-chat:user", json.dumps({"type": 1, "text": "只应来自文件", "startedAtMs": started})))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", ("bubbleId:child-chat:user", json.dumps({"type": 1, "text": "子代理不要单独占一条", "startedAtMs": started})))
    folder = tmp_path / "demo-project" / "agent-transcripts" / "file-chat"
    folder.mkdir(parents=True)
    (folder / "file-chat.jsonl").write_text("", encoding="utf-8")
    store = Store(tmp_path / "state.db")
    observer = LocalCursor(tmp_path, state_db=database)
    observer.poll(store)
    tasks = {task["task_id"]: task for task in store.snapshot()["agents"]}
    assert tasks["live-chat:1"]["state"] == "running"
    assert tasks["live-chat:1"]["request_excerpt"] == "把状态库里的任务接上"
    assert tasks["live-chat:1"]["title"] == "Cursor · Demo"
    assert tasks["done-chat:1"]["state"] == "completed"
    assert tasks["done-chat:2"]["request_excerpt"] == "第二轮"
    assert tasks["done-chat:2"]["state"] == "completed"
    assert "file-chat:1" not in tasks and "child-chat:1" not in tasks
    assert "SECRET-ASSISTANT" not in json.dumps(store.snapshot(), ensure_ascii=False)
    live["conversationCheckpointLastUpdatedAt"] = checkpoint + 1000
    live.pop("unfinishedRunAt")
    with sqlite3.connect(database) as db:
        db.execute("UPDATE composerHeaders SET value=?, lastUpdatedAt=? WHERE composerId=?", (json.dumps(live), checkpoint + 1000, "live-chat"))
    observer.poll(store)
    assert next(task for task in store.snapshot()["agents"] if task["task_id"] == "live-chat:1")["state"] == "completed"


def test_cursor_excerpt_drops_timestamp(tmp_path):
    """任务标题只保留用户请求，不带日志时间戳标签。@param tmp_path 临时目录 @author Kai @date 2026/11/20 09:40"""
    folder = tmp_path / "demo-project" / "agent-transcripts" / "conversation"
    folder.mkdir(parents=True)
    wrapped = "<timestamp>Friday, Nov 20, 2026, 9:28 AM (UTC+8)</timestamp>\n<user_query>\n现在任务里不要带时间戳\n</user_query>"
    (folder / "conversation.jsonl").write_text(json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": wrapped}]}}) + "\n", encoding="utf-8")
    store = Store(tmp_path / "clean.db")
    observer = LocalCursor(tmp_path, state_db=tmp_path / "absent.vscdb")
    observer.poll(store)
    assert store.snapshot()["agents"][0]["request_excerpt"] == "现在任务里不要带时间戳"
    # 已经存进库的旧摘要也要在下一次读取时换成正文。
    with store.connect() as db:
        row = db.execute("SELECT payload FROM tasks").fetchone()
        task = json.loads(row[0])
        task["request_excerpt"] = wrapped[:100]
        db.execute("UPDATE tasks SET payload=? WHERE id=?", (json.dumps(task, ensure_ascii=False), "Cursor:conversation:1"))
    observer.poll(store)
    assert "<timestamp" not in store.snapshot()["agents"][0]["request_excerpt"]
    assert store.snapshot()["agents"][0]["request_excerpt"] == "现在任务里不要带时间戳"


def _cursor_header_db(path, rows):
    """写入只含已读标记的临时会话表。@param path 数据库 @param rows 会话与是否未读 @author Kai @date 2026/11/20 10:12"""
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, value TEXT)")
        for composer_id, unread in rows:
            db.execute("INSERT INTO composerHeaders VALUES (?, ?)", (composer_id, json.dumps({"hasUnreadMessages": unread})))


def test_cursor_read_dismisses_completed(tmp_path):
    """已读且完成超过等待时间的 Cursor 任务自动收起，未读的保留。@param tmp_path 临时目录 @author Kai @date 2026/11/20 10:12"""
    database = tmp_path / "state.vscdb"
    _cursor_header_db(database, [("read-chat", False), ("unread-chat", True)])
    known, unread = read_cursor_read_state(database)
    assert known == {"read-chat", "unread-chat"} and unread == {"unread-chat"}
    store = Store(tmp_path / "read.db")
    old = (datetime.now(TZ) - timedelta(seconds=20)).isoformat()
    fresh = datetime.now(TZ).isoformat()
    for event_id, task_id, when in (("old-read", "read-chat:1", old), ("fresh-read", "read-chat:2", fresh), ("old-unread", "unread-chat:1", old)):
        store.ingest({"event_id": event_id, "task_id": task_id, "tool": "Cursor", "state": "completed", "occurred_at": when, "source": "local-cursor-log"})
    observer = LocalCursor(tmp_path, state_db=database)
    observer.sync_read_state(store)
    viewed = {task["event_id"]: task.get("viewed") for task in store.snapshot()["agents"]}
    assert viewed["old-read"] is True
    assert not viewed["fresh-read"]
    assert not viewed["old-unread"]
    assert read_cursor_read_state(tmp_path / "missing.vscdb") is None


def test_cursor_quota_windows():
    """套餐百分比、团队额度和周周期补齐都能换成余量。@author Kai @date 2026/11/20 09:25"""
    summary = {"billingCycleStart": "2026-11-01T00:00:00.000Z", "billingCycleEnd": "2026-12-01T00:00:00.000Z",
               "individualUsage": {"plan": {"totalPercentUsed": 40, "apiPercentUsed": 10}}}
    windows = normalize_cursor_usage(summary)
    assert "label" not in windows[0] and windows[0]["remaining_percent"] == 60
    assert windows[1]["label"] == "API 额度" and windows[1]["remaining_percent"] == 90
    assert windows[0]["resets_at"]
    team = {"individualUsage": {}, "teamUsage": {"pooled": {"used": 100, "limit": 1000, "remaining": 900}}}
    assert normalize_cursor_usage(team)[0]["remaining_percent"] == 90
    weekly = {"membershipType": "premium", "isUnlimited": False, "individualUsage": {"plan": {"totalPercentUsed": 0}}}
    period = {"billingCycleStart": "1792405460651", "billingCycleEnd": "1793010260651", "planUsage": {"totalPercentUsed": 7}}
    assert normalize_cursor_usage(weekly, period)[0]["remaining_percent"] == 93


def test_opaque_cursor_session_cookie():
    """不透明令牌用账号缓存里的用户编号拼会话，并不再编码令牌。@author Kai @date 2026/11/24 16:10"""
    token = "curs_abc+def/ghi="
    cookie = session_cookie(token, "auth0|user_01EXAMPLE")
    assert cookie == "user_01EXAMPLE%3A%3A" + token


def test_provider_selection(tmp_path):
    """未配置时两个都监听，关掉 Codex 后不再展示它的任务。@param tmp_path 临时目录 @author Kai @date 2026/11/20 09:40"""
    assert enabled_providers(tmp_path) == ["codex", "cursor"]
    (tmp_path / "config.json").write_text(json.dumps({"desk_hub_providers": ["cursor", "other"]}), encoding="utf-8")
    assert enabled_providers(tmp_path) == ["cursor"]
    tasks = [{"tool": "Codex", "task_id": "a"}, {"tool": "Cursor", "task_id": "b"}, {"tool": "custom", "task_id": "c"}]
    kept = visible_tasks(tasks, ["cursor"])
    assert [item["tool"] for item in kept] == ["Cursor", "custom"]
