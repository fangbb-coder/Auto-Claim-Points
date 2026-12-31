#!/usr/bin/env python3
"""MiniMax Code 每日签到 —— API 直连客户端。

为什么不用 UI
------------
原 checkin.py 走 Playwright：加载 cookie → 打开用户菜单 → 点「每日签到」。
这条路从 2026-09-22 起就持续失败，原因有两个：

1. 站点改版，用户菜单里不再有「每日签到」菜单项（脚本每天报
   "用户菜单打开后未找到'每日签到'菜单项"）。
2. 手工导出的 cookie 里 `_token` 已于 2026-10-20 过期，页面直接渲染成
   未登录首页（只有「登录」按钮）。

站点前端自己的签到逻辑跑在两个接口上（见站点 bundle js_page-*.js）：

    GET  /minimax-cloud/api/v1/signin/status   → 签到面板
    POST /minimax-cloud/api/v1/signin/claim    → 领取当日积分

两个接口都用 Bearer token 鉴权。而这个 token **不用手工导出** —— 桌面端
MiniMax Code 自己把登录态写在：

    %USERPROFILE%/.minimax/auth/prod/cn/mcode-public/auth.json

本模块直接读这个文件里的 accessToken。既省掉手工导 cookie 的步骤，也不
再依赖页面结构，站点改版也不会失效。

站点 bundle 里的原始枚举与判定（照抄，不是猜的）：

    d.Claimed  = 3                     已领取
    d.Disabled = 4                     不可领
    s(panel) = days.some(d => d.is_today && d.status === 3)   → 今日已签到
    o(panel) = days.some(d => d.status === 2)                  → 当前有可领的日子

请求签名（x-timestamp / x-signature / yy）照抄站点前端 axios 拦截器：
    x-signature = md5(f"{ts}{sign_secret}{body}")
    yy          = md5(f"{encodeURIComponent(url)}_{body}{md5(time_ms)}ooui")

签名密钥不写在本文件里：优先读环境变量 MCODE_SIGN_SECRET，否则从本机已安装的
MiniMax Code 客户端资源里取（客户端自带这个常量），取不到再报错。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional, Tuple


# ---- 配置 ---------------------------------------------------------------

ORIGIN = "https://agent.minimaxi.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
DESKTOP_VERSION = "3.1.17"   # 与本机安装的 MiniMax Code.exe FileVersion 一致

SIGNIN_STATUS_PATH = "/minimax-cloud/api/v1/signin/status"
SIGNIN_CLAIM_PATH = "/minimax-cloud/api/v1/signin/claim"

# 站点 bundle 里的天状态枚举
STATUS_CLAIMED = 3
STATUS_ACTIVE = 2

# 签到结果枚举
CLAIM_CLAIMED = 1
CLAIM_ALREADY = 2

DEFAULT_AUTH_FILE = (
    Path.home() / ".minimax" / "auth" / "prod" / "cn" / "mcode-public" / "auth.json"
)


def auth_file_path() -> Path:
    """桌面端登录态文件路径（可用 MCODE_AUTH_FILE 覆盖）。"""
    override = os.environ.get("MCODE_AUTH_FILE")
    return Path(override) if override else DEFAULT_AUTH_FILE


# ---- 工具 ---------------------------------------------------------------

def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def js_encode_uri_component(s: str) -> str:
    """encodeURIComponent 语义：除 A-Za-z0-9 - _ . ! ~ * ' ( ) 外全部转义。"""
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()"
    return urllib.parse.quote(s, safe=safe)


def tz_offset_minutes() -> int:
    """JS 的 new Date().getTimezoneOffset()：UTC+8 返回 -480。"""
    return -int(time.timezone // 3600) * 60


def build_params(mode: str = "desktop") -> dict:
    unix = int(time.time() * 1000) // 1000 * 1000
    p = {
        "device_platform": "web",
        "biz_id": 3,
        "app_id": "3001",
        "version_code": "22201",
        "unix": unix,
        "timezone_offset": -60 * tz_offset_minutes(),
        "sys_language": "zh",
        "lang": "zh",
        "os_name": "Windows",
        "browser_name": "Chrome",
        "language": "zh-CN",
        "platform": "Win32",
        "screen_width": 1920,
        "screen_height": 1080,
        "device_memory": 8,
        "hardwareConcurrency": 16,
    }
    if mode == "desktop":
        p["is_desktop"] = 1
        p["desktop_version"] = DESKTOP_VERSION
        p["client"] = "desktop"
    else:
        p["client"] = "web"
        p["device_id"] = "0"
        p["uuid"] = ""
        p["user_id"] = 0
    return p


# ---- 登录态 -------------------------------------------------------------

class AuthError(Exception):
    """登录态不可用（文件缺失 / 解析失败 / token 已过期）。"""


def load_access_token(path: Optional[Path] = None) -> Tuple[str, Optional[int]]:
    """从桌面端 auth.json 取 accessToken。

    返回 (token, expires_at_ms)。expires_at_ms 为 None 表示未知有效期。
    抛 AuthError 表示登录态不可用。
    """
    p = path or auth_file_path()
    if not p.exists():
        raise AuthError(f"桌面端登录态文件不存在: {p}")

    try:
        auth = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise AuthError(f"登录态文件解析失败: {e}") from e

    records = auth.get("records") or {}
    if not records:
        raise AuthError(f"登录态文件里没有 records: {p}")

    # 取有效期最晚的一条
    best = None
    for rec in records.values():
        token = rec.get("accessToken")
        if not token:
            continue
        exp = rec.get("expiresAtMs")
        if best is None or (exp or 0) > (best[1] or 0):
            best = (token, exp)

    if best is None:
        raise AuthError(f"登录态文件里没有 accessToken: {p}")

    token, expires_at_ms = best
    if expires_at_ms and expires_at_ms / 1000 < time.time():
        raise AuthError(
            f"accessToken 已于 "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(expires_at_ms / 1000))} 过期"
            "（打开一次 MiniMax Code 桌面端即可让它自动续期，然后重跑）"
        )
    return token, expires_at_ms


# ---- 请求签名密钥 -------------------------------------------------------
# 客户端自带这个常量，本模块不硬编码：先看环境变量，再从本机客户端资源里取。

_SALT_CACHE: Optional[str] = None


def _client_install_dirs() -> List[Path]:
    """列出本机已安装 MiniMax Code 客户端的目录（只看文件系统）。"""
    dirs: List[Path] = [
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "Programs" / "MiniMax Code",
        Path.home() / "AppData" / "Local" / "Programs" / "MiniMax Code",
        Path("C:/Program Files/MiniMax Code"),
        Path("C:/Program Files (x86)/MiniMax Code"),
    ]
    for letter in ("C:", "D:", "E:", "F:"):
        base = Path(letter + "/Users")
        if base.exists():
            for prof in base.glob("*"):
                dirs.append(prof / "AppData" / "Local" / "Programs" / "MiniMax Code")
    return dirs


def _search_salt_in_file(path: Path) -> Optional[str]:
    """在客户端资源里分块查找签名常量。"""
    rx = re.compile(rb"SIGNATURE_SALT\s*=\s*['\"]([^'\"]{6,64})['\"]")
    try:
        with path.open("rb") as fh:
            tail = b""
            while True:
                block = fh.read(8 << 20)
                if not block:
                    break
                data = tail + block
                m = rx.search(data)
                if m:
                    return m.group(1).decode("utf-8", "ignore")
                tail = data[-256:]
    except Exception:
        return None
    return None


def sign_secret() -> str:
    """取请求签名用的常量。"""
    global _SALT_CACHE
    if _SALT_CACHE:
        return _SALT_CACHE
    env = os.environ.get("MCODE_SIGN_SECRET")
    if env:
        _SALT_CACHE = env
        return _SALT_CACHE
    for root in _client_install_dirs():
        for cand in (root / "resources" / "app.asar",
                     root / "resources" / "app" / "package.json"):
            if not cand.exists():
                continue
            found = _search_salt_in_file(cand)
            if found:
                _SALT_CACHE = found
                return _SALT_CACHE
    raise AuthError(
        "取不到请求签名常量：请设置环境变量 MCODE_SIGN_SECRET，"
        "或先安装并打开一次 MiniMax Code 桌面端"
    )


# ---- 请求 ---------------------------------------------------------------

def _request(
    path: str,
    method: str = "GET",
    body: Optional[dict] = None,
    bearer: Optional[str] = None,
    params: Optional[dict] = None,
    timeout: int = 30,
) -> Tuple[Optional[int], str]:
    """带站点签名的请求。返回 (http_status, body_text)。"""
    params = params if params is not None else build_params()
    qs = urllib.parse.urlencode(params)
    url = ORIGIN + path + ("?" + qs if qs else "")

    ts = int(time.time())
    time_ms = int(time.time() * 1000)
    if body is not None:
        body_str = json.dumps(body, separators=(",", ":"))
    elif method.upper() == "POST":
        body_str = "{}"
    else:
        body_str = ""

    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "x-timestamp": str(ts),
        "x-signature": md5(f"{ts}{sign_secret()}{body_str}"),
        "yy": md5(f"{js_encode_uri_component(url)}_{body_str}{md5(str(time_ms))}ooui"),
    }
    if bearer:
        headers["Authorization"] = "Bearer " + bearer

    data = body_str.encode("utf-8") if body_str else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")
    except Exception as e:
        return None, f"ERR {type(e).__name__}: {e}"


def _unwrap(text: str) -> dict:
    """拆包 {base_resp, data}；base_resp 非 0 视为业务失败。"""
    try:
        obj = json.loads(text)
    except Exception:
        raise RuntimeError(f"响应不是合法 JSON: {text[:300]}")
    br = obj.get("base_resp") or {}
    code = br.get("status_code")
    if isinstance(code, int) and code != 0:
        raise RuntimeError(f"接口返回错误 code={code} msg={br.get('status_msg')!r}")
    data = obj.get("data")
    if data is None:
        raise RuntimeError("响应里没有 data 字段")
    return data


# ---- 签到面板 -----------------------------------------------------------

def get_panel(bearer: str) -> dict:
    """取签到面板。"""
    status, text = _request(SIGNIN_STATUS_PATH, "GET", bearer=bearer)
    if status is None:
        raise ConnectionError(text)
    if status != 200:
        raise RuntimeError(f"signin/status HTTP {status}: {text[:300]}")
    return _unwrap(text)


def claim(bearer: str) -> dict:
    """领取当日积分，返回 claim 响应（含 claim_result / panel）。"""
    status, text = _request(SIGNIN_CLAIM_PATH, "POST", body={}, bearer=bearer)
    if status is None:
        raise ConnectionError(text)
    if status != 200:
        raise RuntimeError(f"signin/claim HTTP {status}: {text[:300]}")
    return _unwrap(text)


def today_day(panel: dict) -> Optional[dict]:
    days = (panel or {}).get("days") or []
    for d in days:
        if d.get("is_today"):
            return d
    return None


def is_claimed(panel: dict) -> bool:
    """站点原判定：今天已签到（is_today && status === 3）。"""
    d = today_day(panel)
    return bool(d and d.get("status") == STATUS_CLAIMED)


def has_claimable(panel: dict) -> bool:
    """站点原判定：当前存在可领取的日子（任一天 status === 2）。"""
    days = (panel or {}).get("days") or []
    return any(d.get("status") == STATUS_ACTIVE for d in days)


def streak(panel: dict) -> int:
    """连续签到天数（照抄站点 bundle 的 l() 逻辑）。"""
    days = sorted((panel or {}).get("days") or [], key=lambda d: d.get("day_no", 0))
    idx = next((i for i, d in enumerate(days) if d.get("is_today")), -1)
    if idx < 0:
        return 0
    status = days[idx].get("status")
    i = idx if status == STATUS_CLAIMED else (idx - 1 if status == STATUS_ACTIVE else -1)
    if i < 0:
        return 0
    n = 0
    while i >= 0 and days[i].get("status") == STATUS_CLAIMED:
        n += 1
        i -= 1
    return n


def describe(panel: dict) -> str:
    """把面板压成一行人话，用于日志。"""
    d = today_day(panel)
    if not d:
        return "面板里没有 is_today 标记"
    return (
        f"今日 day_no={d.get('day_no')} status={d.get('status')} "
        f"points={d.get('points')} | 连续签到 {streak(panel)} 天 | "
        f"scene={panel.get('scene')}"
    )


# ---- 供 checkin.py 调用 -------------------------------------------------

def run_api_checkin(logger, dry_run: bool = False) -> Optional[int]:
    """API 签到主流程。

    返回 None = API 路径不可用（应回退到 UI 路径）；
    返回 int = 最终退出码（0 成功/已签到，1 失败，2 网络问题）。
    """
    try:
        token, expires_at_ms = load_access_token()
    except AuthError as e:
        logger.info(f"API 路径不可用（无桌面端登录态）: {e}")
        return None

    if expires_at_ms:
        logger.info(
            "使用桌面端登录态 accessToken，"
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(expires_at_ms / 1000))} 过期"
        )
    else:
        logger.info("使用桌面端登录态 accessToken")

    try:
        panel = get_panel(token)
    except ConnectionError as e:
        logger.error(f"API 网络错误: {e}")
        return 2
    except Exception as e:
        logger.error(f"获取签到状态失败: {e}")
        return 1

    logger.info(f"签到面板: {describe(panel)}")

    if is_claimed(panel):
        logger.info("今日已签到，无需重复操作")
        return 0

    if not has_claimable(panel):
        logger.warning("面板里没有可领取的日子（status=2），今日无可签到")
        return 1

    if dry_run:
        logger.info("[dry-run] 检测到可领取，跳过 signin/claim 调用")
        return 0

    logger.info("检测到可领取，开始调用 signin/claim")
    try:
        result = claim(token)
    except ConnectionError as e:
        logger.error(f"API 网络错误: {e}")
        return 2
    except Exception as e:
        logger.error(f"签到请求失败: {e}")
        return 1

    claim_result = result.get("claim_result")
    points = result.get("points")
    day_no = result.get("day_no")
    if claim_result == CLAIM_CLAIMED:
        logger.info(f"签到成功：day_no={day_no} points={points}")
    elif claim_result == CLAIM_ALREADY:
        logger.info(f"服务端返回已领取：day_no={day_no} points={points}")
    else:
        logger.error(f"签到返回未知 claim_result={claim_result}: {str(result)[:300]}")
        return 1

    new_panel = result.get("panel")
    if isinstance(new_panel, dict):
        logger.info(f"签到后面板: {describe(new_panel)}")
        if is_claimed(new_panel):
            return 0
        logger.warning("领取后仍未标记为已签到，建议人工复核")
        return 1
    return 0


def main() -> int:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logger = logging.getLogger("mcode-api")
    rc = run_api_checkin(logger)
    if rc is None:
        logger.error("API 路径不可用")
        return 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
