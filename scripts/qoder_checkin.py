#!/usr/bin/env python3
"""Qoder CN 每日自动签到（无头脚本）。

签到入口在哪
------------
Qoder CN 桌面端 左下角账号菜单 →「权益中心」里那张「每天领 100 Credits」活动卡
（每日 10:00（UTC+8）刷新，领取后 30 天有效）。

接口（逆向自 Qoder CN 0.6.11 的 app.asar + 权益中心页面 activity-iframe.js，并已实测）
--------------------------------------------------------------------------------------
OpenAPI: https://openapi.qoder.com.cn

列活动  GET  /sash/api/v1/me/campaigns
        → {"campaigns":[{campaignId,campaignKey,actionType,claimStatus,startAt,endAt,
            benefit:{kind:"CREDITS",amount:100,...},
            placements:[{content:{zh:{title:"每天领 100 Credits",...},en:{...}}}]}],...}

领取    POST /sash/api/v1/me/campaigns/{campaignId}/claim     （无请求体）
        → 200 {"grantId":..., "status":"CLAIMED", "replayed":false,
               "benefit":{...}, "claimedAt":..., "expiresAt":...}
        重复领取是幂等的：200 + "replayed":true（不会重复发积分）

请求头  Authorization: Bearer <token>
        Cosy-ClientType: 10        （桌面端 nl.clientType = 10）
        User-Agent: Qoder
        Accept: application/json
        （桌面端还会带 Cosy-Version / Cosy-Machine* 风控头；实测不带这些也能列活动、
         能领取成功。）

登录态从哪来
------------
Qoder CN 用 Electron safeStorage（Windows 上就是 Chromium OSCrypt v10 + DPAPI）把登录态写在：

    %APPDATA%\com.qodercn.app.stable\auth.v1.dat

主密钥在：

    %APPDATA%\com.qodercn.app.stable\Local State  →  os_crypt.encrypted_key
    （"DPAPI" 前缀 + DPAPI 保护的 32 字节 key）

解密：  DPAPI 解出 32 字节 key → auth.v1.dat 以 "v10" 开头：
        3 字节前缀 + 12 字节 nonce + (ciphertext + 16 字节 tag)，AES-256-GCM，无 AAD。
解出的 JSON： {token("dt-…"), refreshToken("drt-…"), tokenType, expiresAt, refreshTokenExpiresAt,
               user:{id, name, …}}

**脚本每次直接读这两个文件解密，不需要 Qoder CN 在运行，也不落盘缓存 token。**
token 有效期约 28 天（expiresAt），过期后打开一次 Qoder CN 桌面端即可刷新。

怎么选「每日签到」那张卡
------------------------
每天活动实例的 campaignId 会变（例：act-20261215-667），绝不能写死 id。脚本在 campaigns 里挑：
    startAt <= now < endAt      （今天这次窗口）
    且 actionType == "CLAIM_BENEFIT"
    且 benefit.kind == "CREDITS"
    且 标题含「每天领」/ "Daily"（匹配不上时退化为 benefit.amount == 100）
窗口里 claimStatus 为 CLAIMABLE → 调 claim；已是 CLAIMED → 今日已签到。

退出码
------
    0 = 签到成功 或 今日已领取
    1 = 失败（登录态文件读不到/解密失败 / token 失效 / 找不到活动 / 领取后复核不通过）
    2 = 网络问题（超时等）
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
LOG_FILE = HERE / "qoder_checkin.log"

API_BASE = "https://openapi.qoder.com.cn"
CAMPAIGNS_PATH = "/sash/api/v1/me/campaigns"
CLAIM_PATH = "/sash/api/v1/me/campaigns/{cid}/claim"
USAGE_PATH = "/sash/api/v2/me/usage"

CLIENT_TYPE = "10"
USER_AGENT = "Qoder"

APPDATA = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
QODER_DATA_DIR = APPDATA / "com.qodercn.app.stable"
LOCAL_STATE_FILE = QODER_DATA_DIR / "Local State"
AUTH_FILE = QODER_DATA_DIR / "auth.v1.dat"

# 「每天领 100 Credits」活动卡标题（zh / en）
DAILY_TITLE_RE = re.compile(r"每天领|daily", re.IGNORECASE)


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("qoder-checkin")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def beijing_day_key() -> str:
    # 用 gmtime(UTC) 再加 8h，主机本身是 UTC+8 时不会多加一遍
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


# ---- 读取登录态（DPAPI + Chromium v10 AES-256-GCM）-------------------------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_decrypt(blob: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_string_buffer(blob, len(blob))
    din = _DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dout = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(ctypes.byref(din), None, None, None, None, 0,
                                    ctypes.byref(dout))
    if not ok:
        raise OSError(f"CryptUnprotectData 失败 err={ctypes.get_last_error()}")
    try:
        return ctypes.string_at(dout.pbData, dout.cbData)
    finally:
        kernel32.LocalFree(dout.pbData)


def _decrypt_v10(raw: bytes, key: bytes) -> bytes:
    """Chromium OSCrypt v10：b"v10" + 12 字节 nonce + ciphertext+tag（AES-256-GCM，无 AAD）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if raw[:3] != b"v10":
        raise ValueError(f"未知的加密前缀 {raw[:3]!r}（期望 v10）")
    return AESGCM(key).decrypt(raw[3:15], raw[15:], None)


def load_auth(logger: logging.Logger) -> Optional[Dict[str, Any]]:
    """读 Local State 的 DPAPI 密钥 → 解密 auth.v1.dat → 返回 auth JSON。"""
    if not AUTH_FILE.exists():
        logger.error(f"登录态文件不存在: {AUTH_FILE}（请打开并登录一次 Qoder CN 桌面端）")
        return None
    if not LOCAL_STATE_FILE.exists():
        logger.error(f"缺少 Local State: {LOCAL_STATE_FILE}")
        return None
    last_err: Optional[str] = None
    for attempt in range(3):
        try:
            ls = json.loads(LOCAL_STATE_FILE.read_text(encoding="utf-8"))
            ek = base64.b64decode((ls.get("os_crypt") or {}).get("encrypted_key") or "")
            if not ek.startswith(b"DPAPI"):
                raise ValueError("Local State 里的 encrypted_key 不是 DPAPI 格式")
            key = _dpapi_decrypt(ek[5:])
            if len(key) != 32:
                raise ValueError(f"解出的 key 长度是 {len(key)}，期望 32")
            raw = AUTH_FILE.read_bytes()
            auth = json.loads(_decrypt_v10(raw, key))
            if not auth.get("token"):
                raise ValueError("auth.v1.dat 里没有 token 字段")
            return auth
        except Exception as e:  # 文件可能正被桌面端写入，稍后重试
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(0.4)
    logger.error(f"解密 Qoder CN 登录态失败: {last_err}（可尝试打开一次 Qoder CN 桌面端后重跑）")
    return None


def token_expiry_desc(auth: Dict[str, Any]) -> str:
    s = str(auth.get("expiresAt") or "")
    return s or "?"


# ---- 接口 ---------------------------------------------------------------

def api_call(method: str, path: str, token: str, timeout: int = 30) -> Tuple[int, Dict[str, Any]]:
    """返回 (http_status, json)。网络错误抛 ConnectionError。"""
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "Cosy-ClientType": CLIENT_TYPE,
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(API_BASE + path, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw[:300]}
    except urllib.error.URLError as e:
        raise ConnectionError(str(e.reason))
    except Exception as e:
        raise ConnectionError(f"{type(e).__name__}: {e}")


# ---- 活动选择 -------------------------------------------------------------

def campaign_title(c: Dict[str, Any]) -> str:
    for p in (c.get("placements") or []):
        content = p.get("content")
        if isinstance(content, dict):
            for lang_order in ("zh", "zh-CN", "en", "en-US"):
                v = content.get(lang_order)
                if isinstance(v, dict) and v.get("title"):
                    return str(v["title"])
            if content.get("title"):
                return str(content["title"])
    return ""


def campaign_summary(c: Dict[str, Any]) -> str:
    b = c.get("benefit") or {}
    return (f"{c.get('campaignId')} {c.get('campaignKey')} {c.get('actionType')} "
            f"{c.get('claimStatus')} window=[{c.get('startAt')},{c.get('endAt')}) "
            f"benefit={b.get('kind')}:{b.get('amount')} title={campaign_title(c)!r}")


def select_daily_campaigns(campaigns: List[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """挑出当前时间窗内的「每天领 100 Credits」活动（campaignId 每天会变，按特征选）。"""
    active = [c for c in campaigns
              if isinstance(c.get("startAt"), (int, float)) and isinstance(c.get("endAt"), (int, float))
              and c["startAt"] <= now < c["endAt"]]
    cb = [c for c in active if c.get("actionType") == "CLAIM_BENEFIT"]
    credit = [c for c in cb if (c.get("benefit") or {}).get("kind") == "CREDITS"]
    daily = [c for c in credit if DAILY_TITLE_RE.search(campaign_title(c))]
    if not daily:
        daily = [c for c in credit if (c.get("benefit") or {}).get("amount") == 100]
    return daily


def _usage_line(usage: Dict[str, Any]) -> str:
    qu = (usage.get("qoderUsage") or {})
    addon = qu.get("addOnQuota") or {}
    plan = qu.get("userQuota") or {}
    return (f"userQuota remaining={plan.get('remaining')}/{plan.get('total')}, "
            f"addOnQuota remaining={addon.get('remaining')}/{addon.get('total')}")


# ---- 主流程 -------------------------------------------------------------

def run(log_file: Path, dry_run: bool = False, list_only: bool = False) -> int:
    logger = setup_logging(log_file)
    logger.info(f"=== Qoder CN 每日签到 {beijing_day_key()} ===")

    auth = load_auth(logger)
    if not auth:
        return 1
    token = str(auth.get("token") or "")
    user = auth.get("user") or {}
    uid = str(user.get("id") or "")
    logger.info(f"登录态已解密（uid={uid[:8]}…, token expiresAt={token_expiry_desc(auth)}）")

    # 1) 列活动
    try:
        status, resp = api_call("GET", CAMPAIGNS_PATH, token)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if status != 200 or not isinstance(resp.get("campaigns"), list):
        logger.error(f"列活动接口失败: HTTP {status} {json.dumps(resp, ensure_ascii=False)[:300]}")
        if status in (401, 403):
            logger.error("token 可能已失效：请打开一次 Qoder CN 桌面端（它会把登录态写回 auth.v1.dat）后重跑")
        return 1

    campaigns: List[Dict[str, Any]] = resp["campaigns"]
    if list_only:
        logger.info(f"[list] 共 {len(campaigns)} 个活动:")
        for c in campaigns:
            logger.info("  " + campaign_summary(c))
        return 0

    now = int(time.time())
    daily = select_daily_campaigns(campaigns, now)
    if not daily:
        logger.error(f"当前时间窗里没找到「每天领 100 Credits」活动（共 {len(campaigns)} 个活动）")
        for c in campaigns:
            if c.get("actionType") == "CLAIM_BENEFIT":
                logger.error("  候选(CLAIM_BENEFIT): " + campaign_summary(c))
        return 1

    for c in daily:
        logger.info("命中活动: " + campaign_summary(c))

    claimable = [c for c in daily if c.get("claimStatus") == "CLAIMABLE"]
    claimed = [c for c in daily if c.get("claimStatus") == "CLAIMED"]

    if not claimable:
        if claimed:
            logger.info(f"今日已领取（claimStatus=CLAIMED），无需重复操作: "
                        f"{claimed[0].get('campaignId')}")
            return 0
        logger.error("活动存在但状态既不是 CLAIMABLE 也不是 CLAIMED: "
                     + ", ".join(f"{c.get('campaignId')}={c.get('claimStatus')}" for c in daily))
        return 1

    if dry_run:
        logger.info(f"[dry-run] 今日可领取 {len(claimable)} 个活动，跳过 claim 调用")
        return 0

    # 2) 领取
    targets = [c["campaignId"] for c in claimable]
    for cid in targets:
        path = CLAIM_PATH.format(cid=urllib.parse.quote(str(cid), safe=""))
        try:
            status, resp = api_call("POST", path, token)
        except ConnectionError as e:
            logger.error(f"网络错误: {e}")
            return 2
        code_status = str(resp.get("status") or "")
        if status == 200 and code_status == "CLAIMED":
            replayed = bool(resp.get("replayed"))
            if replayed:
                logger.info(f"领取接口返回已领取（replayed=true）: campaign={cid} "
                            f"grantId={resp.get('grantId')}")
            else:
                logger.info(f"签到领取成功: campaign={cid} grantId={resp.get('grantId')} "
                            f"benefit={(resp.get('benefit') or {}).get('kind')}:"
                            f"{(resp.get('benefit') or {}).get('amount')} "
                            f"expiresAt={resp.get('expiresAt')}")
        else:
            logger.error(f"领取失败: campaign={cid} HTTP {status} "
                         f"{json.dumps(resp, ensure_ascii=False)[:300]}")
            if status in (401, 403):
                logger.error("token 可能已失效：请打开一次 Qoder CN 桌面端后重跑")
            return 1

    # 3) 复核：重新列活动，确认目标已变成 CLAIMED
    try:
        status, after = api_call("GET", CAMPAIGNS_PATH, token)
    except ConnectionError as e:
        logger.warning(f"复核时网络错误: {e}")
        return 0
    after_map = {c.get("campaignId"): c for c in (after.get("campaigns") or [])}
    still = [cid for cid in targets if (after_map.get(cid) or {}).get("claimStatus") != "CLAIMED"]
    if still:
        logger.warning(f"领取后状态仍不是 CLAIMED: {still}")
        return 1
    logger.info("复核通过：活动状态 CLAIMED")

    # 4) 附记：用量（仅日志参考，失败不影响退出码）
    try:
        ust, usage = api_call("GET", USAGE_PATH, token)
        if ust == 200:
            logger.info("当前用量: " + _usage_line(usage))
    except Exception:
        pass
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Qoder CN 每日签到")
    p.add_argument("--log-file", type=Path, default=LOG_FILE)
    p.add_argument("--dry-run", action="store_true", help="只查活动状态不领取")
    p.add_argument("--list", action="store_true", help="列出全部活动（调试用），不领取")
    args = p.parse_args()
    return run(args.log_file, args.dry_run, args.list)


if __name__ == "__main__":
    sys.exit(main())
