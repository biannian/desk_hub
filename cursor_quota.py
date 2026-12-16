# Copyright (c) iGroup.
# All rights reserved.
"""只读查询当前登录 Cursor 的套餐余量。

@author Kai
@date 2026/11/20 09:25
@description 令牌只在当次请求中使用，不写入看板缓存，也不记录到日志。
"""

import asyncio
import base64
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SUMMARY_URL = "https://cursor.com/api/usage-summary"
PERIOD_URL = "https://cursor.com/api/dashboard/get-current-period-usage"
# 网页登录态过期后，用本地 refreshToken 换一把新的 accessToken
REFRESH_URL = "https://api2.cursor.sh/oauth/token"
# 不透明令牌没有 JWT sub 时，用户标识写在这份缓存里
PROFILE_KEY = "cursorAuth/cachedScopedProfile"
REFRESH_KEY = "cursorAuth/refreshToken"
# Cursor 桌面端用此标记区分 Electron 加密凭据与旧版明文凭据。
SAFE_STORAGE_PREFIX = "cursor-safe-storage:"


def state_database():
    """定位 Cursor 本地登录状态库。

    @return 状态库路径；未安装时返回空
    @author Kai
    @date 2026/11/20 09:25
    """
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    path = Path(appdata) / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    return path if path.exists() else None


def read_access_token(path=None):
    """以只读方式取出当前登录令牌。

    @param path 可选状态库路径
    @return 访问令牌；未登录时返回空字符串
    @author Kai
    @date 2026/11/24 16:59
    """
    return _read_state_value("cursorAuth/accessToken", path)


def _windows_storage_key(encrypted_key):
    """使用当前 Windows 用户的 DPAPI 打开 Cursor 的存储密钥。

    @param encrypted_key Local State 中带 DPAPI 标记的密钥
    @return Electron 加密密钥
    @author Kai
    @date 2026/11/24 16:59
    """
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        """描述 DPAPI 输入和输出的字节缓冲区。

        @author Kai
        @date 2026/11/24 16:59
        @description 结构布局与 Windows DATA_BLOB 对齐。
        """

        # 字节长度和缓冲区地址。
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    if not encrypted_key.startswith(b"DPAPI"):
        raise ValueError("cursor_storage_key_format")
    protected = ctypes.create_string_buffer(encrypted_key[5:])
    source = DataBlob(len(encrypted_key) - 5, ctypes.addressof(protected))
    result = DataBlob()
    # 禁止后台服务弹出系统对话框，并释放 DPAPI 分配的内存。
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result),
    ):
        raise OSError("cursor_storage_key_unavailable")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _session_access_token(token, path):
    """将 Cursor 访问凭据转换成可用于额度查询的会话令牌。

    @param token 从 Cursor 状态库读取的访问凭据
    @param path Cursor 状态库路径
    @return 访问令牌，仅在当前刷新过程中使用
    @author Kai
    @date 2026/11/24 16:59
    """
    if not token.startswith(SAFE_STORAGE_PREFIX):
        return token
    if sys.platform != "win32" or path is None:
        raise RuntimeError("cursor_storage_unavailable")

    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RuntimeError("cursor_storage_unavailable") from None

    # Electron v10 的布局为版本标记、12 字节随机数、密文和认证标签。
    encoded = token.removeprefix(SAFE_STORAGE_PREFIX).split(":", 1)[-1]
    encrypted = base64.b64decode(encoded, validate=True)
    if not encrypted.startswith(b"v10") or len(encrypted) <= 31:
        raise RuntimeError("cursor_storage_unavailable")
    local_state = json.loads((path.parents[2] / "Local State").read_text(encoding="utf-8"))
    settings = local_state.get("os_crypt") if isinstance(local_state, dict) else None
    encoded_key = settings.get("encrypted_key", "") if isinstance(settings, dict) else ""
    key = _windows_storage_key(base64.b64decode(encoded_key, validate=True))
    try:
        return AESGCM(key).decrypt(encrypted[3:15], encrypted[15:], None).decode("utf-8")
    except InvalidTag:
        raise RuntimeError("cursor_storage_unavailable") from None


def _jwt_sub(token):
    """读取令牌里的用户标识，不校验签名。

    @param token 访问令牌
    @return 用户标识；格式不符时返回空
    @author Kai
    @date 2026/11/20 09:25
    """
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return ""
    subject = data.get("sub") if isinstance(data, dict) else ""
    return subject if isinstance(subject, str) else ""


def _user_id(subject):
    """从 issuer|userId 里取出网页 Cookie 要的用户编号。

    @param subject JWT sub 或 cachedScopedProfile.authId
    @return 用户编号；没有分隔符时原样返回
    @author Kai
    @date 2026/11/24 16:10
    """
    text = str(subject or "").strip()
    if "|" in text:
        text = text.split("|")[-1].strip()
    return text


def _read_state_value(key, path=None):
    """只读 Cursor 状态库里的一项。

    @param key ItemTable 键名
    @param path 可选状态库路径
    @return 文本；没有或读失败时返回空串
    @author Kai
    @date 2026/11/24 16:10
    """
    path = path or state_database()
    if not path:
        return ""
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1) as db:
            row = db.execute("SELECT value FROM ItemTable WHERE key=?", (key,)).fetchone()
    except (OSError, sqlite3.Error):
        return ""
    if not row or row[0] is None:
        return ""
    text = row[0].decode("utf-8", "replace") if isinstance(row[0], bytes) else str(row[0])
    return text.strip().strip('"')


def read_profile_user_id(path=None):
    """读取不透明令牌对应的用户编号。

    @param path 可选状态库路径
    @return 用户编号；缓存里没有时返回空串
    @author Kai
    @date 2026/11/24 16:10
    """
    raw = _read_state_value(PROFILE_KEY, path)
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    auth_id = data.get("authId") if isinstance(data, dict) else ""
    return _user_id(auth_id if isinstance(auth_id, str) else "")


def session_cookie(token, user_id=""):
    """拼出网页额度接口要的会话 Cookie 值。

    令牌本身不再做百分号编码，避免把不透明令牌里的符号改掉。

    @param token 访问令牌
    @param user_id 用户编号；JWT 可留空
    @return WorkosCursorSessionToken 的值
    @author Kai
    @date 2026/11/24 16:10
    """
    identity = _user_id(user_id) or _user_id(_jwt_sub(token))
    if identity:
        return identity + "%3A%3A" + token
    return token


def _number(value):
    """接受接口里的数字或数字字符串。

    @param value 原始字段
    @return 有限数字；无法解析时返回空
    @author Kai
    @date 2026/11/20 09:25
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _epoch_seconds(value):
    """把账期时间统一成 Unix 秒。

    @param value ISO 时间或毫秒/秒时间戳
    @return Unix 秒；无法解析时返回空
    @author Kai
    @date 2026/11/20 09:25
    """
    number = _number(value)
    if number is not None:
        return number / 1000 if number > 10**11 else number
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp()


def _cycle(payload):
    """读取账期结束时刻和窗口长度。

    @param payload 用量响应
    @return 重置时刻秒数和窗口分钟数
    @author Kai
    @date 2026/11/20 09:25
    """
    if not isinstance(payload, dict):
        return None, None
    end = _epoch_seconds(payload.get("billingCycleEnd"))
    start = _epoch_seconds(payload.get("billingCycleStart"))
    minutes = round((end - start) / 60) if start and end and end > start else None
    return (int(end) if end else None), (int(minutes) if minutes and minutes > 0 else None)


def _window(label, used_percent, resets_at, minutes):
    """把已用百分比转换成看板余量窗口。

    @param label 窗口名称
    @param used_percent 已用百分比
    @param resets_at 重置时刻
    @param minutes 窗口分钟数
    @return 余量窗口；百分比无效时返回空
    @author Kai
    @date 2026/11/20 09:25
    """
    if used_percent is None:
        return None
    used = min(100.0, max(0.0, used_percent))
    # 空名称表示不再重复「套餐额度」，只保留剩余比例。
    window = {"remaining_percent": round(100 - used, 1), "resets_at": resets_at}
    if label:
        window["label"] = label
    if minutes:
        window["minutes"] = minutes
    return window


def _plan_windows(plan, resets_at, minutes, label):
    """从套餐对象提取至多两个余量窗口。

    @param plan 套餐用量对象
    @param resets_at 重置时刻
    @param minutes 窗口分钟数
    @param label 主窗口名称
    @return 余量窗口列表
    @author Kai
    @date 2026/11/20 09:25
    """
    if not isinstance(plan, dict):
        return []
    windows = []
    total = _number(plan.get("totalPercentUsed"))
    auto = _number(plan.get("autoPercentUsed"))
    api = _number(plan.get("apiPercentUsed"))
    primary = _window(label, total if total is not None else auto, resets_at, minutes)
    if primary:
        windows.append(primary)
    if api is not None and not any(abs(api - (100 - item["remaining_percent"])) <= 0.5 for item in windows):
        extra = _window("API 额度", api, resets_at, minutes)
        if extra:
            windows.append(extra)
    if windows:
        return windows[:2]
    used = _number(plan.get("used"))
    limit = _number(plan.get("limit"))
    if used is None or not limit or limit <= 0:
        return []
    remaining = _number(plan.get("remaining"))
    percent = (limit - remaining) / limit * 100 if remaining is not None else used / limit * 100
    window = _window(label, percent, resets_at, minutes)
    return [window] if window else []


def _unused(windows):
    """判断一组窗口是否还没有实际消耗。

    @param windows 余量窗口
    @return 没有窗口或全部仍为百分之百
    @author Kai
    @date 2026/11/20 09:25
    """
    return not windows or all(item.get("remaining_percent") == 100 for item in windows)


def normalize_cursor_usage(summary, period=None):
    """选择和看板一致的 Cursor 余量窗口。

    @param summary usage-summary 响应
    @param period 当前周期响应，可空
    @return 余量窗口列表
    @author Kai
    @date 2026/11/20 09:25
    """
    summary = summary if isinstance(summary, dict) else {}
    resets_at, minutes = _cycle(summary)
    individual = summary.get("individualUsage") if isinstance(summary.get("individualUsage"), dict) else {}
    windows = _plan_windows(individual.get("plan"), resets_at, minutes, "")
    if not windows:
        windows = _plan_windows(individual.get("overall"), resets_at, minutes, "")
    if not windows:
        team = summary.get("teamUsage") if isinstance(summary.get("teamUsage"), dict) else {}
        windows = _plan_windows(team.get("pooled"), resets_at, minutes, "团队额度")
    period_windows = []
    if isinstance(period, dict):
        period_end, period_minutes = _cycle(period)
        period_windows = _plan_windows(period.get("planUsage"), period_end, period_minutes, "")
    membership = str(summary.get("membershipType") or "")
    period_days = (period_minutes or 0) / 1440 if isinstance(period, dict) else 0
    if period_windows and (membership.startswith("unified_") or _unused(windows) or 0 < period_days < 27):
        return period_windows
    if windows:
        return windows
    if summary.get("isUnlimited") is True:
        unlimited = _window("不限额度", 0, resets_at, minutes)
        return [unlimited] if unlimited else []
    return period_windows


def _request(url, token, method="GET", body=None, user_id=""):
    """携带登录态请求 Cursor 用量接口。

    @param url 接口地址
    @param token 访问令牌
    @param method 请求方法
    @param body 可选 JSON 正文
    @param user_id 不透明令牌对应的用户编号
    @return 解析后的对象
    @author Kai
    @date 2026/11/24 16:10
    """
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
        "Origin": "https://cursor.com",
        "Cookie": "WorkosCursorSessionToken=" + session_cookie(token, user_id),
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError("signed_out") from None
        raise RuntimeError("quota_query_failed") from None
    if not isinstance(payload, dict):
        raise RuntimeError("quota_query_failed")
    return payload


def fetch_usage(token, user_id=""):
    """读取套餐摘要，周额度账号再补当前周期。

    @param token 访问令牌
    @param user_id 不透明令牌对应的用户编号
    @return 摘要和当前周期
    @author Kai
    @date 2026/11/24 16:10
    """
    summary = _request(SUMMARY_URL, token, user_id=user_id)
    period = None
    membership = str(summary.get("membershipType") or "")
    summary_unused = summary.get("isUnlimited") is not True and _unused(normalize_cursor_usage(summary))
    if membership.startswith("unified_") or summary_unused:
        try:
            period = _request(PERIOD_URL, token, "POST", {}, user_id=user_id)
        except (RuntimeError, OSError, ValueError, TimeoutError):
            period = None
    return summary, period


def refresh_session(refresh_token):
    """用 refreshToken 换一把新的访问令牌。

    @param refresh_token Cursor 保存在本地的刷新令牌
    @return 新的访问令牌；服务要求重新登录时返回空串
    @author Kai
    @date 2026/11/24 16:10
    """
    if not refresh_token:
        return ""
    request = urllib.request.Request(
        REFRESH_URL,
        data=json.dumps({"grant_type": "refresh_token", "refresh_token": refresh_token}).encode(),
        headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": "https://cursor.com"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError("signed_out") from None
        raise RuntimeError("quota_query_failed") from None
    if not isinstance(payload, dict) or payload.get("shouldLogout") is True:
        return ""
    token = payload.get("access_token")
    return token.strip() if isinstance(token, str) else ""


class CursorQuota:
    """独立于任务的一分钟 Cursor 额度轮询器。

    @author Kai
    @date 2026/11/20 09:25
    @description 查询失败时保留上次余量，不用会话活跃度代替账户额度。
    """

    def __init__(self, cache):
        """初始化持久化余量。

        @param cache 看板缓存路径
        @author Kai
        @date 2026/11/20 09:25
        """
        # 只保存余量数字和更新时间，不保存登录令牌。
        self.cache = cache
        self.snapshot = {}
        self.status = "pending"
        # 由看板按配置决定是否查询；默认允许，关闭后跳过本轮。
        self.allowed = lambda: True
        try:
            saved = json.loads(Path(cache).read_text(encoding="utf-8"))
            if isinstance(saved, dict) and isinstance(saved.get("limits"), list):
                self.snapshot = saved
        except (OSError, ValueError):
            pass

    def refresh(self):
        """刷新真实余量；失败保留历史读数。

        @author Kai
        @date 2026/11/24 16:59
        """
        try:
            path = state_database()
            saved_token = read_access_token(path)
            if not saved_token:
                self.status = "signed_out"
                return
            token = _session_access_token(saved_token, path)
            # JWT 自带用户标识，优先使用它，防止退出重登后资料缓存仍指向上个账号。
            user_id = _jwt_sub(token) or read_profile_user_id(path)
            try:
                summary, period = fetch_usage(token, user_id)
            except RuntimeError as exc:
                if str(exc) != "signed_out" or saved_token.startswith(SAFE_STORAGE_PREFIX):
                    raise
                # 旧的不透明令牌会被网页接口拒绝，先换票再查一次
                token = refresh_session(_read_state_value(REFRESH_KEY, path))
                if not token:
                    raise RuntimeError("signed_out") from None
                summary, period = fetch_usage(token, _jwt_sub(token) or user_id)
            windows = normalize_cursor_usage(summary, period)
            if not windows:
                raise RuntimeError("quota_missing")
            self.snapshot = {
                "limits": windows,
                "limits_updated_at": datetime.now(timezone.utc).isoformat(),
                "quota_source": "account_query",
            }
            self.status = "ok"
            temporary = Path(self.cache).with_suffix(".tmp")
            temporary.write_text(json.dumps(self.snapshot), encoding="utf-8")
            temporary.replace(self.cache)
        except RuntimeError as exc:
            self.status = "signed_out" if str(exc) == "signed_out" else "unavailable"
        except (OSError, ValueError, TimeoutError, TypeError):
            self.status = "unavailable"

    async def run(self):
        """启动即查询，此后每分钟刷新。

        @author Kai
        @date 2026/11/20 09:25
        """
        if os.environ.get("DESK_HUB_CURSOR_QUOTA") == "off":
            while True:
                await asyncio.sleep(3600)
        while True:
            if self.allowed():
                await asyncio.to_thread(self.refresh)
            await asyncio.sleep(60)
