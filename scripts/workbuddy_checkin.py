#!/usr/bin/env python3
"""WorkBuddy 每日自动签到（无头脚本）。

为什么是 API 直连
-----------------
WorkBuddy 桌面端（腾讯，Electron）的每日签到入口在头像区域的「每日签到」气泡 /
用户菜单。桌面端是 GUI 应用，cron 会话里不可用电脑操控，所以直接调它自己的接口
（逆向自 resources/app.asar，非猜测）：

    endpoint = https://www.workbuddy.cn        （登录态 auth.domain，也是产品配置的 endpoint）

    状态  POST {endpoint}/v2/billing/meter/checkin-activity-status
    领取  POST {endpoint}/v2/billing/meter/daily-checkin
    请求体  {}
    鉴权  Authorization: Bearer <accessToken>
    必需头  X-User-Id: <account.uid>
            （个人账号无 enterpriseId → 不带 X-Enterprise-Id / X-Tenant-Id）

    状态响应: {"code":0,"data":{"active":true,"today_checked_in":false,
               "daily_credit":100,"today_credit":100,"streak_days":..,"total_credits":..,...}}
    领取响应: HTTP 200 {"code":0,"data":{...}}            → 成功
              已签到时 HTTP 400 {"code":10001,"msg":"今天已签到，请明天再来"} → 视为已签到

token 从哪来
------------
桌面端把登录态存在本地文件（字段级 AES-256-GCM 加密）：
    %LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\workbuddy-desktop.info
加密密钥（"atRestSecretKey"，每次安装随机）只在 WorkBuddy 进程内存里有明文。
本脚本只读扫描运行中的 WorkBuddy 主进程内存拿到这串密钥（不写内存、不注入、
不关闭用户的 WorkBuddy），用它解密 auth 文件里的 accessToken / refreshToken，
再把 accessToken 缓存到 workbuddy_token.json。
之后每天优先用缓存 token 无头请求，**不需要 WorkBuddy 在运行**。
accessToken 有效期约 28 天（expiresAt 来自 auth 文件）；过期且 WorkBuddy 在跑时
重走一次「扫内存 → 解密」，取到新 token 后覆盖缓存。

退出码
------
    0 = 签到成功 或 今日已签到
    1 = 失败（没找到密钥 / token 失效 / 接口业务错误 / 签到后复核不通过）
    2 = 网络问题（超时等），明天再观察
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "workbuddy_token.json"
LOG_FILE = HERE / "workbuddy_checkin.log"

API_BASE = "https://www.workbuddy.cn"
STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CLAIM_PATH = "/v2/billing/meter/daily-checkin"

LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
AUTH_DIR = LOCAL_APPDATA / "CodeBuddyExtension" / "Data" / "Public" / "auth"
AUTH_FILE = AUTH_DIR / "workbuddy-desktop.info"
WB_HOME = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".workbuddy"

# 加密字段的 AAD 上下文（逆向自 app.asar/main/file-authentication-storage.js）
AUTH_PURPOSE = "workbuddy-auth-session"
AUTH_RESOURCE_ID = "auth/workbuddy-desktop.info"

# token 剩余有效期低于这个秒数就当作过期（留出余量，避免签到到一半过期）
TOKEN_REFRESH_MARGIN_S = 12 * 3600

# claim 返回这些 code 视为「今天已签到」而不是失败
CLAIM_ALREADY_CODES = {10001}  # 10001 = "今天已签到，请明天再来"

# 内存里 atRestSecretKey 的 JSON 片段（native loggerGet() 返回的 build capability JSON）
SECRET_RE = re.compile(rb'\{"version":1,"atRestSecretKey":"([A-Za-z0-9+/=]{44})"')


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("workbuddy-checkin")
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


# ---- WorkBuddy 进程与内存扫描 --------------------------------------------

def _run_ps(ps: str, timeout: int = 30) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout)
        return out.stdout or ""
    except Exception:
        return ""


def workbuddy_main_pids() -> List[int]:
    """运行中的 WorkBuddy 主进程 pid（Electron 根进程，排除 --type= 子进程和 --stdio daemon）。"""
    raw = _run_ps(
        "Get-CimInstance Win32_Process -Filter \"Name='WorkBuddy-app.exe'\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    raw = raw.strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception:
        return []
    if isinstance(items, dict):
        items = [items]
    pids: List[int] = []
    for it in items:
        cmd = (it.get("CommandLine") or "")
        if "--type=" in cmd or "--stdio" in cmd:
            continue
        pid = it.get("ProcessId")
        if isinstance(pid, int):
            pids.append(pid)
    return pids


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD),
                ("RegionSize", ctypes.c_size_t),
                ("State", wt.DWORD),
                ("Protect", wt.DWORD),
                ("Type", wt.DWORD)]


def scan_memory_for_atrest_secret() -> Optional[str]:
    """只读扫描 WorkBuddy 主进程内存，取 build capability JSON 里的 atRestSecretKey。

    返回 base64 字符串（44 字符）；找不到返回 None。
    只申请 PROCESS_QUERY_INFORMATION | PROCESS_VM_READ，不写内存、不注入、不结束进程。
    """
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    MEM_PRIVATE = 0x20000
    PAGE_GUARD = 0x100
    PAGE_NOACCESS = 0x01

    k32.OpenProcess.restype = wt.HANDLE
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.ReadProcessMemory.restype = wt.BOOL

    chunk = 1 << 20
    max_region = 512 * 1024 * 1024

    for pid in workbuddy_main_pids():
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            addr = 0
            while addr < 0x7FFFFFFFFFFF:
                mbi = _MBI()
                if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr),
                                          ctypes.byref(mbi), ctypes.sizeof(mbi)):
                    break
                base = mbi.BaseAddress or 0
                size = int(mbi.RegionSize)
                if size == 0:
                    break
                if (mbi.State == MEM_COMMIT and mbi.Type == MEM_PRIVATE
                        and not (mbi.Protect & PAGE_GUARD)
                        and not (mbi.Protect & PAGE_NOACCESS)
                        and size <= max_region):
                    off = 0
                    while off < size:
                        want = min(chunk, size - off)
                        buf = ctypes.create_string_buffer(want)
                        got = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(
                            h, ctypes.c_void_p(base + off), buf, want, ctypes.byref(got))
                        if ok and got.value:
                            raw = buf.raw[:got.value]
                            m = SECRET_RE.search(raw)
                            if m:
                                return m.group(1).decode("ascii")
                            # 命中在 UTF-16LE 字符串里（字符间夹 0）时，去掉 0 再找
                            if raw.count(b"\x00") > len(raw) // 4:
                                m = SECRET_RE.search(raw.replace(b"\x00", b""))
                                if m:
                                    return m.group(1).decode("ascii")
                        off += want
                addr = base + size
        except Exception:
            pass
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
    return None


# ---- 解密 auth 文件 -------------------------------------------------------

def _encode_u32(v: int) -> bytes:
    return struct.pack(">I", v)


def _length_prefixed(s) -> bytes:
    b = s.encode("utf-8") if isinstance(s, str) else s
    return _encode_u32(len(b)) + b


def _build_aad(key_id: str, suite: int, framing: str, purpose: str,
               resource_id: str, field_path: str) -> bytes:
    """sym-v1 认证上下文 AAD —— 照抄 app.asar/main/credential-protection.js + src2.js。

    实测（探针解密成功）：sym-v1 的 AAD 到 final 字节就结束，不像更高版本那样
    再拼 purpose / resourceId / fieldPath；多拼会 InvalidTag。
    """
    h = {"file": "WBEF1", "field": "WBEV1", "record": "WBER1", "stream": "WBES1"}[framing]
    m = {"file": 1, "field": 2, "record": 3, "stream": 4}[framing]
    parts = [
        b"WB-AAD\x00",
        b"\x01",
        _length_prefixed(h),
        _length_prefixed("sym-v1"),
        _encode_u32(suite),
        _length_prefixed(key_id),
        bytes([m]),
        b"\x00",  # optional sequence (undefined)
        b"\x00",  # final (undefined)
    ]
    return b"".join(parts)


def _derive_atrest_key(secret_b64: str) -> Tuple[bytes, str]:
    """atRestSecretKey(base64 字符串) → (32 字节 AES key, keyId)。

    app 的 normalizeAtRestKeyPayload: key = sha256(atRestSecretKey 字符串的 utf8 字节)
    deriveAtRestKeyId: sha256(key).hexdigest()[:16]
    """
    key = hashlib.sha256(secret_b64.encode("utf-8")).digest()
    key_id = hashlib.sha256(key).hexdigest()[:16]
    return key, key_id


def _decrypt_field(wrapper, key: bytes, key_id: str, field_path: str) -> str:
    """解密 {$wbEncrypted:1, envelope:"<base64 json>"} 字段；明文 str 直接返回。"""
    if isinstance(wrapper, str):
        return wrapper
    if not isinstance(wrapper, dict) or wrapper.get("$wbEncrypted") != 1:
        raise ValueError(f"{field_path}: 不是加密字段包装")
    env = json.loads(base64.b64decode(wrapper["envelope"]))
    if env.get("suite") != 1:
        raise ValueError(f"{field_path}: 不支持的 suite {env.get('suite')}")
    if env.get("keyId") != key_id:
        raise ValueError(f"{field_path}: keyId 不匹配（文件 {env.get('keyId')} != 内存密钥 {key_id}）")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = base64.b64decode(env["nonce"])
    tag = base64.b64decode(env["authTag"])
    ct = base64.b64decode(env["ciphertext"])
    aad = _build_aad(key_id, 1, "field", AUTH_PURPOSE, AUTH_RESOURCE_ID, field_path)
    return AESGCM(key).decrypt(nonce, ct + tag, aad).decode("utf-8")


def _jwt_exp(token: str) -> Optional[int]:
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp"))
    except Exception:
        return None


def read_session_from_disk(logger: logging.Logger) -> Optional[Tuple[str, str, int]]:
    """扫内存拿密钥 → 解密 auth 文件 → 返回 (accessToken, uid, expiresAt_s)。"""
    if not AUTH_FILE.exists():
        logger.error(f"auth 文件不存在: {AUTH_FILE}（请打开并登录一次 WorkBuddy 桌面端）")
        return None
    secret = scan_memory_for_atrest_secret()
    if not secret:
        logger.warning("WorkBuddy 没在运行（或主进程内存里没找到密钥），拿不到新 token")
        return None
    try:
        key, key_id = _derive_atrest_key(secret)
        j = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        auth = j.get("auth") or {}
        account = j.get("account") or {}
        tok = _decrypt_field(auth.get("accessToken"), key, key_id, "/auth/accessToken")
        uid = str(account.get("uid") or "")
        if not tok or not uid:
            logger.error("解密 auth 文件得到的 token / uid 为空")
            return None
        exp_ms = auth.get("expiresAt")
        if isinstance(exp_ms, (int, float)) and exp_ms > 10**12:
            exp_s = int(exp_ms // 1000)
        else:
            exp_s = _jwt_exp(tok) or 0
        logger.info(f"从 auth 文件解密出 token（uid={uid[:8]}…, expires={time.strftime('%Y-%m-%d %H:%M', time.localtime(exp_s)) if exp_s else '?'}）")
        return tok, uid, exp_s
    except Exception as e:
        logger.warning(f"解密 auth 文件失败: {type(e).__name__}: {e}")
        return None


# ---- token 缓存 ----------------------------------------------------------

def load_cached_token(logger: logging.Logger) -> Optional[Tuple[str, str, int]]:
    if not TOKEN_FILE.exists():
        return None
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        tok = d.get("token"); uid = d.get("uid"); exp = int(d.get("expiresAt") or 0)
    except Exception:
        return None
    if not tok or not uid:
        return None
    if exp and exp - TOKEN_REFRESH_MARGIN_S <= time.time():
        logger.info("缓存 token 已过期")
        return None
    return tok, uid, exp


def save_token_cache(token: str, uid: str, exp: int) -> None:
    data = {"token": token, "uid": uid, "expiresAt": exp, "savedAt": int(time.time())}
    try:
        TOKEN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def ensure_token(logger: logging.Logger, force_refresh: bool = False
                 ) -> Optional[Tuple[str, str]]:
    """返回 (token, uid)。优先用缓存；缓存缺失/过期/强制刷新时扫内存解密。"""
    if not force_refresh:
        cached = load_cached_token(logger)
        if cached:
            tok, uid, exp = cached
            logger.info(f"使用缓存 token（{time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))} 过期）")
            return tok, uid

    # 需要新 token：WorkBuddy 在跑才拿得到密钥
    fresh = read_session_from_disk(logger)
    if fresh:
        tok, uid, exp = fresh
        save_token_cache(tok, uid, exp)
        return tok, uid

    # 回落：过期边界内的缓存也还能用（到期前 12h 的余量而已）
    if not force_refresh and TOKEN_FILE.exists():
        try:
            d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            tok = d.get("token"); uid = d.get("uid"); exp = int(d.get("expiresAt") or 0)
            if tok and uid and (not exp or exp > time.time()):
                logger.warning("新 token 取不到，暂用仍有效的缓存 token")
                return tok, uid
        except Exception:
            pass

    logger.error(
        "拿不到 WorkBuddy token：缓存缺失/已过期，且 WorkBuddy 主进程没在运行。"
        "请打开一次 WorkBuddy 桌面端（保持登录）后重跑 —— 它启动时会把登录态刷新并写回 auth 文件。")
    return None


# ---- 接口 ---------------------------------------------------------------

def app_version() -> str:
    try:
        d = json.loads((WB_HOME / "last-launch.json").read_text(encoding="utf-8"))
        v = d.get("version")
        if v:
            return str(v)
    except Exception:
        pass
    return "5.12.3"


def api_call(path: str, token: str, uid: str, timeout: int = 30) -> Tuple[int, dict]:
    """POST {} 到签到接口。返回 (http_status, json)；网络错误抛 ConnectionError。"""
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "X-User-Id": uid,
        "User-Agent": f"WorkBuddy/{app_version()}",
    }
    req = urllib.request.Request(API_BASE + path, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "ignore"))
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


def beijing_day_key() -> str:
    # 用 gmtime(UTC) 再加 8h，主机本身是 UTC+8 时不会再多加一遍
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


# ---- 主流程 -------------------------------------------------------------

def run(log_file: Path, dry_run: bool = False, force_refresh: bool = False) -> int:
    logger = setup_logging(log_file)
    logger.info(f"=== WorkBuddy 每日签到 {beijing_day_key()} ===")

    cred = ensure_token(logger, force_refresh=force_refresh)
    if not cred:
        return 1
    token, uid = cred

    # 1) 查状态
    try:
        status, resp = api_call(STATUS_PATH, token, uid)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if status != 200 or resp.get("code") != 0:
        logger.error(f"签到状态接口失败: HTTP {status} {json.dumps(resp, ensure_ascii=False)[:300]}")
        if status in (401, 403):
            logger.error("token 可能已失效：请打开一次 WorkBuddy 桌面端后用 --refresh-token 重试")
        return 1

    d = resp.get("data") or {}
    if d.get("active") is False:
        logger.warning(f"签到活动当前不可用: {json.dumps(resp, ensure_ascii=False)[:300]}")
        return 1

    logger.info(
        f"状态: today_checked_in={d.get('today_checked_in')} streak_days={d.get('streak_days')} "
        f"today_credit={d.get('today_credit')} total_credits={d.get('total_credits')} "
        f"activity={d.get('activity_name')}")

    if d.get("today_checked_in"):
        logger.info(f"今日已签到，无需重复操作（连续 {d.get('streak_days')} 天，累计 {d.get('total_credits')} 积分）")
        return 0

    if dry_run:
        logger.info("[dry-run] 今日未签到，跳过 claim 调用")
        return 0

    # 2) 领取
    try:
        status, resp = api_call(CLAIM_PATH, token, uid)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    code = resp.get("code")
    if status == 200 and code == 0:
        logger.info(f"签到请求成功: {json.dumps(resp, ensure_ascii=False)[:300]}")
    elif code in CLAIM_ALREADY_CODES:
        logger.info(f"签到接口返回「已签到」({code}): {resp.get('msg')}")
    else:
        logger.error(f"签到失败: HTTP {status} {json.dumps(resp, ensure_ascii=False)[:300]}")
        return 1

    # 3) 复核
    try:
        _, after = api_call(STATUS_PATH, token, uid)
    except ConnectionError as e:
        logger.warning(f"复核时网络错误: {e}")
        return 0
    ad = after.get("data") or {}
    if after.get("code") == 0 and ad.get("today_checked_in"):
        logger.info(f"复核通过：今日已签到（today_credit={ad.get('today_credit')}, "
                    f"streak_days={ad.get('streak_days')}, total_credits={ad.get('total_credits')}）")
        return 0
    logger.warning(f"领取后状态仍不是已签到: {json.dumps(after, ensure_ascii=False)[:300]}")
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="WorkBuddy 每日签到")
    p.add_argument("--log-file", type=Path, default=LOG_FILE)
    p.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    p.add_argument("--refresh-token", action="store_true",
                   help="忽略缓存 token，重新从 WorkBuddy 进程内存 + auth 文件解密")
    args = p.parse_args()
    return run(args.log_file, args.dry_run, args.refresh_token)


if __name__ == "__main__":
    sys.exit(main())
