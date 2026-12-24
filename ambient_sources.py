# Copyright (c) iGroup China.
# All rights reserved.
"""
看板空闲画面的默认来源与配置解析。

只保留本机网络能打开的星空图片和哔哩哔哩直播间。
YouTube 嵌入页即使返回成功，视频流也经常播不出来。

@author Kai
@date 2026/12/16 18:09
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

# 视频和频道使用不同长度的标识，校验完整字段，避免截断无效输入。
YOUTUBE_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
                 "youtube-nocookie.com", "www.youtube-nocookie.com"}

# 2026/12/16 18:09 核对：泸沽湖房间正在直播，另两间为轮播；全天空图能直接下载。
DEFAULT_AMBIENT_SOURCES = [
    {
        "title": "泸沽湖星空",
        "type": "bilibili",
        "room_id": "22694438",
        "category": "星空",
        "note": "哔哩哔哩慢直播，校验时正在直播",
    },
    {
        "title": "4K 星空轮播",
        "type": "bilibili",
        "room_id": "23547336",
        "category": "星空",
        "note": "未开播时是轮播，不一定有实时星空",
    },
    {
        "title": "瞬间看地球",
        "type": "bilibili",
        "room_id": "1629664",
        "category": "地球",
        "note": "地球画面轮播",
    },
    {
        "title": "SkiesLIVE 全天空",
        "type": "image",
        "url": "https://www.skieslive.com/allsky/allsky.jpg",
        "category": "星空",
        "note": "直接图片，约数分钟更新一次",
    },
    {
        "title": "阿塔卡马高原星空",
        "type": "youtube",
        "video_id": "BVKRAzTSnB0",
        "category": "星空",
        "note": "YouTube 直播，播放请求 1080p",
    },
    {
        "title": "国际空间站",
        "type": "youtube",
        "video_id": "zY-ep8L9KGQ",
        "category": "地球",
        "note": "YouTube 直播，播放请求 1080p",
    },
    {
        "title": "东京涩谷",
        "type": "youtube",
        "video_id": "5B4LmH4JbnY",
        "category": "街景",
        "note": "YouTube 直播，播放请求 1080p",
    },
    {
        "title": "纽约时代广场",
        "type": "youtube",
        "video_id": "ZxCeWQ3Lcig",
        "category": "街景",
        "note": "YouTube 直播，播放请求 1080p",
    },
]


# 这些平台用房间号播放。抖音页面经常拒绝被嵌进看板，检查时会单独说明。
ROOM_TYPES = ("bilibili", "douyin", "huya", "douyu")


def sources_to_text(sources: list[dict]) -> str:
    """把画面列表写成设置框里的一行一条。"""
    lines = []
    for source in sources:
        kind = str(source.get("type") or "")
        title = str(source.get("title") or "").strip()
        if kind == "youtube":
            target = str(source.get("url") or source.get("video_id") or source.get("channel_id") or "").strip()
        elif kind in ROOM_TYPES:
            target = str(source.get("room_id") or "").strip()
        else:
            target = str(source.get("url") or "").strip()
        if title and kind and target:
            lines.append(f"{title} | {kind} | {target}")
    return "\n".join(lines)


def _room_id(kind: str, target: str) -> str:
    """从房间号或直播链接里取出平台识别的房间。"""
    import re
    match = re.search(r"(?:live\.douyin\.com|huya\.com|douyu\.com)/([A-Za-z0-9_]+)", target, re.I)
    if match:
        token = match.group(1)
        if kind in ("bilibili", "douyin"):
            digits = "".join(ch for ch in token if ch.isdigit())
            return digits
        return token
    if kind in ("bilibili", "douyin"):
        return "".join(ch for ch in target if ch.isdigit())
    compact = target.strip()
    if compact.isalnum():
        return compact
    return ""


def parse_sources(text: str) -> tuple[list[dict], list[str]]:
    """
    解析设置框文本。

    每行格式：标题 | 类型 | 地址或房间号。
    类型可以是 image、page、youtube、bilibili、douyin、huya、douyu。
    空文本表示继续用已校验的默认画面。
    """
    errors: list[str] = []
    sources: list[dict] = []
    raw = (text or "").strip()
    if not raw:
        return [], errors
    for index, line in enumerate(raw.splitlines(), start=1):
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        parts = [part.strip() for part in body.split("|")]
        if len(parts) != 3:
            errors.append(f"第 {index} 行要写成：标题 | 类型 | 地址")
            continue
        title, kind, target = parts
        lowered = target.lower()
        if kind == "youtube" or "youtube.com" in lowered or "youtu.be" in lowered:
            youtube = _youtube_target(target)
            if not youtube:
                errors.append(f"第 {index} 行的 YouTube 地址无法识别")
                continue
            sources.append({
                "title": title,
                "type": "youtube",
                "category": "YouTube",
                **youtube,
            })
            continue
        if kind in ROOM_TYPES:
            room_id = _room_id(kind, target)
            if not room_id:
                errors.append(f"第 {index} 行的{kind}房间号无效")
                continue
            sources.append({
                "title": title,
                "type": kind,
                "room_id": room_id,
                "category": "直播",
            })
        elif kind in ("image", "page"):
            if not lowered.startswith("https://"):
                errors.append(f"第 {index} 行需要 https 地址")
                continue
            sources.append({
                "title": title,
                "type": kind,
                "url": target,
                "category": "图片" if kind == "image" else "网页",
            })
        else:
            errors.append("第 %s 行类型只能是 image、page、youtube、bilibili、douyin、huya 或 douyu" % index)
    return sources, errors


def _youtube_target(target: str) -> dict | None:
    """解析完整的 YouTube 标识，并保留合法的原始网址。

    @param target 视频网址、视频 ID 或频道 ID
    @return 可用于嵌入的标识和用户给出的原始网址
    @author Kai
    @date 2026/12/17 13:50
    """
    text = (target or "").strip()
    if YOUTUBE_VIDEO_ID.fullmatch(text):
        return {"video_id": text}
    if YOUTUBE_CHANNEL_ID.fullmatch(text):
        return {"channel_id": text}
    try:
        parsed = urlsplit(text)
        if (parsed.scheme != "https" or parsed.hostname not in YOUTUBE_HOSTS
                or parsed.username is not None or parsed.port not in (None, 443)):
            return None
    except ValueError:
        return None
    parts = parsed.path.strip("/").split("/")
    params = parse_qs(parsed.query)
    video_id = ""
    channel_id = ""
    # 仅识别官方网址中定义的目标位置，避免其他查询值被误当作 ID。
    if parsed.hostname == "youtu.be" and len(parts) == 1:
        video_id = parts[0]
    elif parts == ["watch"]:
        video_id = (params.get("v") or [""])[0]
    elif parts == ["embed", "live_stream"]:
        channel_id = (params.get("channel") or [""])[0]
    elif len(parts) == 2:
        if parts[0] in {"embed", "live", "shorts"}:
            video_id = parts[1]
        elif parts[0] == "channel":
            channel_id = parts[1]
    if YOUTUBE_VIDEO_ID.fullmatch(video_id):
        return {"video_id": video_id, "url": text}
    if YOUTUBE_CHANNEL_ID.fullmatch(channel_id):
        return {"channel_id": channel_id, "url": text}
    return None


def sanitize_source(item) -> dict | None:
    """只保留能安全嵌进看板的一条画面。"""
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()
    kind = str(item.get("type") or "").strip()
    if not title:
        return None
    if kind == "youtube":
        youtube = _youtube_target(
            str(item.get("url") or item.get("video_id") or item.get("channel_id") or "")
        )
        if not youtube:
            return None
        return {
            "title": title,
            "type": "youtube",
            "category": str(item.get("category") or "YouTube"),
            "note": str(item.get("note") or ""),
            **youtube,
        }
    if kind in ROOM_TYPES:
        room_id = _room_id(kind, str(item.get("room_id") or item.get("url") or ""))
        if not room_id:
            return None
        return {
            "title": title,
            "type": kind,
            "room_id": room_id,
            "category": str(item.get("category") or "直播"),
            "note": str(item.get("note") or ""),
        }
    if kind in ("image", "page"):
        url = str(item.get("url") or "").strip()
        if url.startswith("https://") and "youtube.com" not in url and "youtu.be" not in url:
            return {
                "title": title,
                "type": kind,
                "url": url,
                "category": str(item.get("category") or ""),
                "note": str(item.get("note") or ""),
            }
    return None


def sanitize_command(command):
    """桌面发来的播放指令只保留动作、时间和一条已清洗的画面。"""
    if not isinstance(command, dict):
        return None
    action = str(command.get("action") or "")
    if action not in ("play", "stop", "next", "source"):
        return None
    result = {"action": action, "at": str(command.get("at") or "")}
    if action in ("play", "source") and command.get("source"):
        source = sanitize_source(command.get("source"))
        if source:
            result["source"] = source
    return result


def effective_sources(configured) -> list[dict]:
    """读取已启用的轮播画面，没有自定义列表时使用默认画面。

    @param configured 已保存的画面列表
    @return 可播放的已启用画面
    @author Kai
    @date 2026/12/23 11:37
    """
    if not isinstance(configured, list) or not configured:
        chosen = DEFAULT_AMBIENT_SOURCES
    else:
        chosen = configured
    safe = []
    for item in chosen:
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        source = sanitize_source(item)
        if source:
            safe.append(source)
    # 自定义列表全部停用时保持空列表，不自动恢复默认直播。
    return safe


def _open(url: str, timeout: float, proxy: str | None = None):
    """带浏览器标识请求。哔哩哔哩对没有标识的请求会返回 412。"""
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.youtube.com/",
            "Accept": "application/json,text/plain,*/*",
        },
    )
    return opener.open(request, timeout=timeout)


def check_source(source: dict, timeout: float = 8) -> str:
    """
    向来源发一次只读请求，判断现在能不能打开。

    @return 给人看的检查结果
    """
    kind = source.get("type")
    try:
        if kind == "bilibili":
            room_id = source.get("room_id")
            url = f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}"
            with _open(url, timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            status = int((payload.get("data") or {}).get("live_status") or 0)
            if status == 1:
                return "正在直播"
            # 轮播不是实时直播，按环境画面规则视为未开播。
            return "当前未开播"
        if kind == "youtube":
            video_id = source.get("video_id")
            channel_id = source.get("channel_id")
            if video_id:
                url = f"https://www.youtube-nocookie.com/embed/{video_id}"
            else:
                url = f"https://www.youtube-nocookie.com/embed/live_stream?channel={channel_id}"
            with _open(url, timeout, "http://127.0.0.1:7897") as response:
                status = getattr(response, "status", 200)
                body = response.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            if status and int(status) >= 400:
                return f"嵌入页打不开（{status}）。请确认代理放行 youtube.com 和 googlevideo.com"
            # HTTP 200 只代表嵌入壳可访问，不代表直播正在播。
            playability = re.search(r'"playabilityStatus"\s*:\s*\{\s*"status"\s*:\s*"([^"]+)"', body)
            if playability and playability.group(1) != "OK":
                return "YouTube 当前不可播放"
            if not re.search(r'"isLiveNow"\s*:\s*true', body):
                return "YouTube 当前未开播或不是实时直播"
            return "正在直播"
        if kind == "douyin":
            url = f"https://live.douyin.com/{source.get('room_id')}"
            with _open(url, timeout) as response:
                status = getattr(response, "status", 200)
            if status and int(status) >= 400:
                return f"房间打不开（{status}）"
            return "页面能打开。抖音通常禁止嵌在看板里"
        if kind == "huya":
            url = f"https://liveshare.huya.com/iframe/{source.get('room_id')}"
        elif kind == "douyu":
            url = f"https://www.douyu.com/{source.get('room_id')}"
        else:
            url = str(source.get("url") or "")
        with _open(url, timeout) as response:
            content_type = response.headers.get("Content-Type", "")
            status = getattr(response, "status", 200)
            body = response.read(512 * 1024) if kind == "page" else b""
        if status and int(status) >= 400:
            return f"打开失败（{status}）"
        if kind == "image":
            if "image" not in content_type:
                return f"打开了，但不是图片（{content_type or '未知类型'}）"
            return "可以打开"
        if kind == "page" and urlsplit(url).path.lower().endswith(".m3u8"):
            playlist = body.decode("utf-8", errors="replace")
            if not playlist.lstrip().startswith("#EXTM3U") or "#EXT-X-ENDLIST" in playlist:
                return "媒体流已结束或播放列表无效"
            return "正在直播"
        # 普通网页、平台嵌入页返回 200 不等于直播有流，不能当作可播放。
        return "页面可访问，但无法确认直播状态"
    except (OSError, urllib.error.URLError, ValueError, TimeoutError) as exc:
        return f"打不开：{exc}"
