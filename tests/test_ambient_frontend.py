# Copyright (c) iGroup.
# All rights reserved.
"""空闲环境窗口前端契约回归。"""

from pathlib import Path


def _html() -> str:
    return (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")


def test_ambient_mode_is_landscape_only_and_waits_five_minutes():
    html = _html()
    assert "const AMBIENT_IDLE_MS = 5 * 60 * 1000" in html
    assert 'window.matchMedia("(orientation: landscape)").matches' in html
    assert "online && !document.hidden" in html
    assert "if (!eligible || hasOutstandingTasks())" in html


def test_ambient_mode_keeps_work_quota_and_attendance_visible():
    html = _html()
    assert 'id="taskQuota"' in html
    assert 'id="ambientClockIn"' in html
    assert 'id="ambientTarget"' in html
    assert 'id="ambientClockOut"' in html
    assert "grid-template-columns:minmax(190px, 30%) minmax(0, 1fr)" in html


def test_ambient_sources_cover_sky_space_ocean_and_places():
    html = _html()
    for source_id in (
        "BVKRAzTSnB0",       # ALMA starry sky
        "_HZDjlfTuvQ",       # Kiso meteor camera
        "zY-ep8L9KGQ",       # NASA ISS
        "eQ_foBERmzA",       # Monterey jelly cam
        "w3LjpFhySTg",       # Monterey kelp forest
        "TuVOKRP7IBA",       # Redondo Beach pier
        "5B4LmH4JbnY",       # Shibuya crossing
        "_o2Ejpmets8",       # Haneda airport
        "ZxCeWQ3Lcig",       # Times Square
        "z_Dn0wGfGSU",       # Waikiki Beach
    ):
        assert source_id in html
    assert "UCwtwNjuQsTiCK8EUJtJd8YQ" in html  # Oceanside Harbor live channel
    assert "https://www.skieslive.com/allsky/allsky.jpg" in html


def test_video_is_muted_and_stops_when_task_or_clockout_returns():
    html = _html()
    assert 'mute:"1"' in html
    assert "frame.allow = \"autoplay; encrypted-media; picture-in-picture\"" in html
    assert "if (Number.isFinite(punchedOut) && punchedOut >= started) return false;" in html
    assert 'return latestSessionTasks().some(task => !["completed", "interrupted"].includes(task.state));' in html
    assert "function leaveAmbientMode()" in html
