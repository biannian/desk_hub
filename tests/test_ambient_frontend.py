# Copyright (c) iGroup.
# All rights reserved.
"""空闲环境窗口前端契约回归。

@author Kai
@date 2026/12/17 10:35
@description 验证看板任务优先级和画面切换。
"""

from pathlib import Path


def _html() -> str:
    return (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")


def test_ambient_mode_reads_desktop_settings():
    html = _html()
    assert "desk_hub_ambient_idle_minutes" in html
    assert "desk_hub_ambient_sources" in html
    assert "desk_hub_ambient_command" in html
    assert 'id="ambientControl"' not in html
    assert "youtube-nocookie.com/embed/" in html
    assert "vq=hd1080" in html
    assert 'window.matchMedia("(orientation: landscape)").matches' in html
    assert "const holdTaskPage = hasActiveTasks();" in html


def test_ambient_mode_keeps_work_quota_and_attendance_visible():
    html = _html()
    assert 'id="taskQuota"' in html
    assert 'id="ambientClockIn"' in html
    assert 'id="ambientTarget"' in html
    assert 'id="ambientClockOut"' in html
    assert "grid-template-columns:minmax(132px, 16%) minmax(0, 1fr)" in html


def test_ambient_player_uses_verified_domestic_sources():
    html = _html()
    assert "live-activity-player.html?" in html
    assert "live.douyin.com" in html
    assert "liveshare.huya.com/iframe/" in html
    assert 'mute=1' in html
    assert "source.type === \"image\"" in html
    assert "source.type === \"bilibili\"" in html


def test_bilibili_live_frame_hides_interaction_overlays():
    """验证嵌入直播默认隐藏会遮挡画面的交互内容。

    @author Kai
    @date 2026/12/17 12:34
    """
    html = _html()
    assert 'danmaku:"0", sendpanel:"0", send:"0", entrance:"0", recommend:"0"' in html
    assert 'enableAutoPlayTips:"0"' in html
    assert 'quality:"1", fullscreen:"1"' in html


def test_video_stops_when_task_or_clockout_returns():
    """验证活动任务和工作时段决定视频是否自动放大。

    @author Kai
    @date 2026/12/17 13:18
    """
    html = _html()
    assert "if (Number.isFinite(punchedOut) && punchedOut >= started) return false;" in html
    assert 'return latestSessionTasks().some(task => ["queued", "running", "waiting_user"].includes(task.state));' in html
    assert "hasOutstandingTasks()" not in html
    assert "const canExpand = !holdTaskPage &&" in html
    assert "enterAmbientMode(undefined, true);" in html
    assert "function leaveAmbientMode()" in html
    assert 'document.body.classList.remove("ambient-mode", "ambient-leaving")' in html
    assert "needsReview(task)" in html


def test_live_title_uses_header_without_taking_video_space():
    """验证大小两种布局共用顶栏标题，播放器区域没有额外的标题行。

    @author Kai
    @date 2026/12/17 13:34
    """
    html = _html()
    header = html.split("<header>", 1)[1].split("</header>", 1)[0]
    panel = html.split('<section id="ambientPanel"', 1)[1].split("</section>", 1)[0]
    meta = header.split('<div id="headerMeta">', 1)[1]
    assert meta.index('id="ambientRoomName"') < meta.index('id="clock"')
    assert 'id="ambientRoomName"' not in panel
    assert html.count('id="ambientRoomName"') == 1
    assert 'text("ambientRoomName", source.title || "直播画面");' in html


def test_embedded_player_keeps_controls_reachable():
    """验证播放器接受点击，底部控件留在可视范围内。

    @author Kai
    @date 2026/12/17 11:51
    """
    html = _html()
    assert "#ambientPlayer iframe { pointer-events:auto; }" in html
    assert "#ambientPlayer iframe, #ambientPlayer img { display:block; width:100%; height:100%;" in html
    assert 'frame.allow = "autoplay; fullscreen";' in html
    assert "height:calc(100% + 132px)" not in html
