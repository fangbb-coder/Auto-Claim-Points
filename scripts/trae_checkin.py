#!/usr/bin/env python3
"""TRAE CN 每日自动签到。

为什么是 API 直连而不是点界面
----------------------------
签到入口在 TRAE 桌面端「左下角账号 → 每日领 100 积分 → 签到」。
但 TRAE 是 Electron 应用：
- 电脑操控类方案在 cron / 后台会话里**不可用**（需要在交互桌面会话里）；
- 界面文案和 CSS module 类名会随版本漂移。

所以直接逆向它自己的接口（见下），做成无头脚本。

接口（逆向自 resources/app/out/main.js，非猜测）
------------------------------------------------
    ugApi        = https://api.trae.cn          （boot config 的 ugApi 字段）
    状态  POST {ugApi}/trae/api/v2/ug/checkin_credits/status
    领取  POST {ugApi}/trae/api/v2/ug/checkin_credits/claim
    请求体  {"req_source": 1}
    鉴权    Authorization: Cloud-IDE-JWT <token>
    必需头  x-device-id（其余 x-device-type / x-os-version / x-app-version 可选）

状态响应：
    {"checked_in": bool, "enable": bool, "credits": num,
     "extra_credits": num, "did_checked_in": bool, "code": 0, "message": "success"}
领取响应：
    {"code": 0, "message": "success"}   // code!=0 即业务失败

token 从哪来
------------
主进程把登录态存在原生安全存储里（iCubeAuthInfo://…，磁盘上是加密的），
所以磁盘上拿不到明文。但主进程会通过 IPC 把**明文 JWT** 给渲染进程：

    globalThis.vscode.ipcRenderer.invoke("vscode:sandbox::main-invoke-getUserInfo")
        -> { token, userId, ... }

这个 JWT 是 RS256、有效期 14 天。本脚本把它缓存到 trae_token.json，
之后每天直接用缓存的 token 无头请求，**不需要 TRAE 在运行**。
只有 token 过期（约每 14 天）时才需要连上 TRAE 刷新一次。

刷新方式：TRAE 必须以 `--remote-debugging-port=<port>` 启动，
然后用 Playwright attach 上去取 token。脚本会自动：
    TRAE 没在跑  → 用调试端口启动它，取完 token 再关掉
    TRAE 在跑且带端口 → 直接 attach
    TRAE 在跑但没端口 → 报错退出（不擅自关用户正在用的 IDE）

退出码
------
    0 = 签到成功 或 今日已签到
    1 = 失败（token 失效 / 接口业务错误 / 签到后校验不通过）
    2 = 网络问题（超时等），明天再观察
"""

from __future__ import annotations

import argparse
import json
import os
import os
import os
import logging
import random
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "trae_token.json"
LOG_FILE = HERE / "trae_checkin.log"

UG_API = "https://api.trae.cn"
STATUS_PATH = "/trae/api/v2/ug/checkin_credits/status"
CLAIM_PATH = "/trae/api/v2/ug/checkin_credits/claim"

TRAE_EXE = Path(
    str(Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "Programs" / "Trae CN" / "Trae CN.exe")
)
TRAE_ROAMING = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "Trae CN"

CDP_PORT = 9222
DEBUG_PORT_FLAG = f"--remote-debugging-port={CDP_PORT}"

IPC_GET_USER = "vscode:sandbox::main-invoke-getUserInfo"
IPC_GET_STATUS = "vscode:sandbox::main-invoke-fetchCheckinCreditsStatus"

# token 剩余有效期低于这个小时数就当作过期（留出余量）
TOKEN_REFRESH_MARGIN_S = 12 * 3600

# claim 返回 code=9074「当前参与用户太多，请稍后再试」有两种成因（2026-11-25 实测）：
#   1) x-device-id 不是客户端注册过的设备号 ← **最常见**，那句文案是误导性的，跟人多人少无关
#   2) 真·服务端瞬时过载
# 排查顺序：先确认 registered_device_id() 能取到注册号；设备号正确仍 9074 才按退避重试。
# 加随机抖动，避免多实例同时重试再次撞上同一高峰。退避总窗口约 22 分钟。
CLAIM_MAX_ATTEMPTS = 7
CLAIM_BACKOFF_S = (30, 60, 120, 180, 300, 600)


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("trae-checkin")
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


# ---- 设备标识 -----------------------------------------------------------

# x-device-id 必须是客户端在服务端「注册过」的那串十进制数字，
# 它写在 storage.json 的**键名**里：iCubeAuthInfo://icube-dc:<15~16位数字>
# 用 machineid 里的 UUID 或自己编的号，服务端一律回 9074「当前参与用户太多」——
# 这句文案是误导性的，与人多人少无关（2026-11-25 实测：换真实注册号后立刻签到成功）。
DEVICE_ID_RE = re.compile(r"iCubeAuthInfo://icube-dc:(\d+)")


def registered_device_id() -> Optional[str]:
    """从 storage.json 键名里抠出服务端注册过的设备号。"""
    sj = TRAE_ROAMING / "User" / "globalStorage" / "storage.json"
    try:
        raw = sj.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    m = DEVICE_ID_RE.search(raw)
    return m.group(1) if m else None


def device_id() -> str:
    """x-device-id：客户端在服务端注册过的十进制设备号。

    注意：别用 machineid（那是 UUID，不是注册号），也别自己生成 ——
    错值会被服务端伪装成 9074「当前参与用户太多」。
    取不到就返回空串，由调用方明确报错（而不是带着错值去打接口）。
    """
    return registered_device_id() or ""


def app_version() -> str:
    try:
        sj = TRAE_ROAMING / "User" / "globalStorage" / "storage.json"
        d = json.loads(sj.read_text(encoding="utf-8"))
        v = d.get("iCubeLastVersion")
        if v:
            return str(v)
    except Exception:
        pass
    return "3.4.24"


# ---- token --------------------------------------------------------------

def load_user_id() -> Tuple[Optional[str], Optional[str]]:
    """返回 (token, userId)。没有缓存或读失败都返回 (None, None)。"""
    if not TOKEN_FILE.exists():
        return None, None
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    return d.get("token"), d.get("userId")

def load_token() -> Tuple[Optional[str], Optional[int]]:
    """返回 (token, exp)。没有缓存或读失败都返回 (None, None)。"""
    if not TOKEN_FILE.exists():
        return None, None
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    return d.get("token"), d.get("exp")


def save_token(token: str, exp: Optional[int], user_id: Optional[str]) -> None:
    TOKEN_FILE.write_text(json.dumps({
        "token": token,
        "exp": exp,
        "userId": user_id,
        "saved_at": int(time.time()),
    }, ensure_ascii=False, indent=1), encoding="utf-8")


def token_is_fresh(exp: Optional[int]) -> bool:
    if not exp:
        return False
    return (exp - TOKEN_REFRESH_MARGIN_S) > time.time()


def decode_jwt_exp(token: str) -> Optional[int]:
    try:
        import base64
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp"))
    except Exception:
        return None


# ---- TRAE 进程 / CDP ----------------------------------------------------

def cdp_alive(port: int = CDP_PORT) -> bool:
    import urllib.request as u
    try:
        with u.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def trae_running() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Trae CN.exe", "/NH"],
            capture_output=True, text=True, timeout=20)
        return "Trae CN.exe" in (out.stdout or "")
    except Exception:
        return False


def port_free(port: int = CDP_PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) != 0


# ---- 进程内存兜底取 token ----------------------------------------------
# 背景（2026-12-03 实测）：token 过期时，若用户正开着 TRAE CN 且没开调试端口，
# 旧的 CDP 路径会卡住（不能擅自关用户的 IDE）。但主进程已经把明文 JWT 通过
# IPC 发给了渲染进程，所以**运行中的 TRAE 进程内存里就有当前 token**。
# 这里只读扫描自己进程的内存（PROCESS_VM_READ），不写、不关、不干扰用户。
# 安全边界：只取 RS256 且 payload.data.id 与已知签到账号一致、且未过期的 JWT。

MEM_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")


def _jwt_header_alg(token: str) -> Optional[str]:
    try:
        import base64
        p = token.split(".")[0]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p)).get("alg")
    except Exception:
        return None


def _trae_pids() -> list[int]:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Trae CN.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=20)
    except Exception:
        return []
    pids: list[int] = []
    for line in (out.stdout or "").splitlines():
        parts = [p.strip(chr(34)) for p in line.split(chr(34) + "," + chr(34))]
        if len(parts) > 1 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def scan_memory_for_token(logger: logging.Logger) -> Optional[Tuple[str, Optional[int], Optional[str]]]:
    """只读扫描运行中的 TRAE CN 进程内存，取有效的 Cloud-IDE-JWT。

    返回 (token, exp, userId)；找不到返回 None。
    只读打开进程内存，不修改任何东西，也不终止用户的 TRAE。
    """
    try:
        import ctypes
        import ctypes.wintypes as wt
    except Exception:
        return None

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    PAGE_GUARD = 0x100
    PAGE_NOACCESS = 0x01

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p),
                    ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wt.DWORD),
                    ("RegionSize", ctypes.c_size_t),
                    ("State", wt.DWORD),
                    ("Protect", wt.DWORD),
                    ("Type", wt.DWORD)]

    k32.OpenProcess.restype = wt.HANDLE
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.ReadProcessMemory.restype = wt.BOOL

    # 只接受「已注册设备号」那个账号的 token，避免抓到别的 JWT
    _, cached_uid = load_user_id()
    found: dict[str, tuple] = {}
    chunk = 1 << 20
    max_region = 256 * 1024 * 1024

    for pid in _trae_pids():
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            addr = 0
            max_addr = 0x7FFFFFFFFFFF
            while addr < max_addr:
                mbi = MBI()
                if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr),
                                         ctypes.byref(mbi), ctypes.sizeof(mbi)):
                    break
                base = mbi.BaseAddress or 0
                size = int(mbi.RegionSize)
                if size == 0:
                    break
                readable = (mbi.State == MEM_COMMIT
                            and not (mbi.Protect & PAGE_GUARD)
                            and not (mbi.Protect & PAGE_NOACCESS)
                            and size <= max_region)
                if readable:
                    off = 0
                    while off < size:
                        want = min(chunk, size - off)
                        buf = ctypes.create_string_buffer(want)
                        got = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(
                            h, ctypes.c_void_p(base + off), buf, want, ctypes.byref(got))
                        if ok and got.value:
                            for m in MEM_JWT_RE.finditer(buf.raw[:got.value]):
                                tok = m.group(0).decode("ascii", "ignore")
                                if tok in found:
                                    continue
                                if _jwt_header_alg(tok) != "RS256":
                                    continue
                                exp = decode_jwt_exp(tok)
                                if not exp or exp <= time.time():
                                    continue
                                try:
                                    import base64
                                    p = tok.split(".")[1]
                                    p += "=" * (-len(p) % 4)
                                    pay = json.loads(base64.urlsafe_b64decode(p))
                                except Exception:
                                    continue
                                uid = (pay.get("data") or {}).get("id")
                                if cached_uid and uid != cached_uid:
                                    continue
                                found[tok] = (exp, uid)
                        off += want
                addr = base + size
        except Exception:
            pass
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass

    if not found:
        return None
    # 选有效期最长的那个（同一个账号可能有新旧两个 token）
    tok, (exp, uid) = max(found.items(), key=lambda kv: kv[1][0])
    logger.info(f"从运行中的 TRAE 进程内存取到 token（{time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))} 过期）")
    return tok, exp, uid

def launch_trae_with_debug(logger: logging.Logger) -> bool:
    if not TRAE_EXE.exists():
        logger.error(f"TRAE 安装不存在: {TRAE_EXE}")
        return False
    logger.info(f"启动 TRAE CN（带 {DEBUG_PORT_FLAG}）")
    subprocess.Popen([str(TRAE_EXE), DEBUG_PORT_FLAG],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        if cdp_alive():
            logger.info("CDP 调试端口已就绪")
            return True
        time.sleep(1)
    logger.error("等待 TRAE 调试端口超时")
    return False


def close_trae(logger: logging.Logger) -> None:
    logger.info("关闭本次由脚本启动的 TRAE CN")
    subprocess.run(["taskkill", "/IM", "Trae CN.exe", "/F"],
                   capture_output=True, text=True, timeout=30)
    time.sleep(2)


def wait_for_workbench_target(wait_s: int = 120) -> bool:
    """等 TRAE 的工作台页面出现。

    注意：调试端口会比页面先就绪（实测 1s vs 6s），而 Playwright 的
    connect_over_cdp 在连接那一刻会快照目标列表 —— 连早了页面就永远等不到。
    所以先用 /json/list 探活（它始终反映实时目标），再连接。
    """
    import urllib.request as u
    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            with u.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=5) as r:
                targets = json.loads(r.read().decode("utf-8", "ignore"))
            for t in targets:
                url = t.get("url", "")
                if t.get("type") == "page" and ("solo-lite" in url or "workbench" in url):
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def fetch_token_via_cdp(logger: logging.Logger,
                        wait_s: int = 120) -> Optional[Tuple[str, Optional[int], Optional[str]]]:
    """attach 到 TRAE，取明文 JWT。返回 (token, exp, userId)。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error("缺少 playwright，无法通过 CDP 取 token")
        return None

    if not wait_for_workbench_target(wait_s):
        logger.error(f"{wait_s}s 内没等到 TRAE 工作台页面")
        return None

    deadline = time.time() + wait_s
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
            try:
                extra_pages = []
                for ctx in browser.contexts:
                    ctx.on("page", lambda pg: extra_pages.append(pg))

                while time.time() < deadline:
                    pages = [pg for c in browser.contexts for pg in c.pages] + extra_pages
                    for pg in pages:
                        try:
                            info = pg.evaluate(
                                """async (ch) => {
                                    const v = globalThis.vscode;
                                    if (!v || !v.ipcRenderer) return null;
                                    return await v.ipcRenderer.invoke(ch);
                                }""",
                                IPC_GET_USER)
                        except Exception:
                            info = None
                        if info and info.get("token"):
                            token = info["token"]
                            return token, decode_jwt_exp(token), info.get("userId")
                    logger.info("等待 TRAE 主页面就绪…")
                    time.sleep(3)
            finally:
                browser.close()
    except Exception as e:
        logger.error(f"CDP 取 token 失败: {type(e).__name__}: {e}")
        return None

    logger.error(f"{wait_s}s 内没拿到 token")
    return None


def ensure_token(logger: logging.Logger, allow_launch: bool = True) -> Optional[str]:
    """拿到可用 token：缓存有效就直接用，否则连上 TRAE 刷新。"""
    token, exp = load_token()
    if token and token_is_fresh(exp):
        logger.info(f"使用缓存 token（{time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))} 过期）")
        return token

    if token:
        logger.warning("缓存 token 已过期，尝试刷新")
    else:
        logger.info("没有缓存 token，尝试从 TRAE 获取")

    launched = False
    if not cdp_alive():
        if not allow_launch:
            logger.error("TRAE 未带调试端口运行，且不允许脚本启动它")
            return None
        if trae_running():
            # 用户正开着 TRAE：不能擅自关它的 IDE，但它的进程内存里
            # 就有明文 JWT —— 先走这条只读兜底路径。
            got_mem = scan_memory_for_token(logger)
            if got_mem:
                tok, exp, uid = got_mem
                save_token(tok, exp, uid)
                return tok
            logger.error(
                "TRAE CN 正在运行但没有开调试端口，无法取 token。"
                "请退出 TRAE CN 后重跑（脚本会自动启动它、取完 token 再关闭）。")
            return None
        if not port_free():
            logger.error(f"端口 {CDP_PORT} 被占用")
            return None
        if not launch_trae_with_debug(logger):
            return None
        launched = True

    got = fetch_token_via_cdp(logger)
    if launched:
        close_trae(logger)

    if not got:
        return None
    token, exp, uid = got
    save_token(token, exp, uid)
    if exp:
        logger.info(
            f"已刷新 token（{time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))} 过期）")
    else:
        logger.info("已刷新 token")
    return token


# ---- 接口 ---------------------------------------------------------------

def api_call(path: str, token: str, body: Optional[dict] = None,
             timeout: int = 30) -> Tuple[Optional[int], dict]:
    """调签到接口。返回 (http_status, 解析后的 json)。"""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Authorization": "Cloud-IDE-JWT " + token,
        "User-Agent": f"TRAE-CN/{app_version()}",
        "x-device-id": device_id(),
        "x-device-type": "Windows",
        "x-os-version": "10.0.26300",
        "x-app-version": app_version(),
    }
    payload = json.dumps(body if body is not None else {"req_source": 1}).encode()
    req = urllib.request.Request(UG_API + path, data=payload,
                                 headers=headers, method="POST")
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
    """站点口径的「今天」：服务端时间 + 8 小时。"""
    return time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * 3600))


# ---- 主流程 -------------------------------------------------------------

def run(log_file: Path, dry_run: bool = False, allow_launch: bool = True) -> int:
    logger = setup_logging(log_file)
    logger.info(f"=== TRAE CN 每日签到 {beijing_day_key()} ===")

    # 先验设备号：拿不到说明桌面端从没在这台机器注册过，早失败早提示，
    # 也避免白白拉起 TRAE 却依然打不通 claim。
    if not device_id():
        logger.error(
            "没找到客户端注册设备号"
            "（storage.json 键名 iCubeAuthInfo://icube-dc:<15~16位数字>）。"
            "说明 TRAE CN 桌面端从没在这台机器上注册过设备 —— "
            "请打开一次 TRAE CN 桌面端登录后再重跑。")
        return 1

    token = ensure_token(logger, allow_launch=allow_launch)
    if not token:
        return 1

    # 1) 查状态
    try:
        status, data = api_call(STATUS_PATH, token)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if status != 200:
        logger.error(f"signin/status HTTP {status}: {data}")
        return 1

    logger.info(f"状态: {json.dumps(data, ensure_ascii=False)}")

    if data.get("enable") is False:
        logger.warning("服务端返回 enable=false，签到功能当前不可用")
        return 1

    if data.get("checked_in"):
        logger.info("今日已签到，无需重复操作")
        return 0

    if dry_run:
        logger.info("[dry-run] 今日未签到，跳过 claim 调用")
        return 0

    # 2) 领取（9074=服务端瞬时过载，退避重试）
    for attempt in range(1, CLAIM_MAX_ATTEMPTS + 1):
        try:
            status, data = api_call(CLAIM_PATH, token)
        except ConnectionError as e:
            logger.error(f"网络错误: {e}")
            return 2
        if status != 200:
            logger.error(f"signin/claim HTTP {status}: {data}")
            return 1

        code = data.get("code")
        if code == 0:
            break
        if code == 9074 and attempt < CLAIM_MAX_ATTEMPTS:
            wait = CLAIM_BACKOFF_S[attempt - 1] + random.randint(0, 20)
            logger.warning(f"服务端繁忙(9074)，{wait}s 后第 {attempt + 1} 次重试："
                           f"{data.get('message')}")
            time.sleep(wait)
            continue
        logger.error(f"签到失败: code={code} message={data.get('message')}")
        return 1
    logger.info(f"签到请求成功: {json.dumps(data, ensure_ascii=False)}")

    # 3) 复核
    try:
        _, after = api_call(STATUS_PATH, token)
    except ConnectionError as e:
        logger.warning(f"复核时网络错误: {e}")
        return 0
    if after.get("checked_in"):
        logger.info(f"复核通过：今日已签到（credits={after.get('credits')}, "
                    f"extra_credits={after.get('extra_credits')}）")
        return 0
    logger.warning(f"领取后状态仍不是已签到: {json.dumps(after, ensure_ascii=False)}")
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="TRAE CN 每日签到")
    p.add_argument("--log-file", type=Path, default=LOG_FILE)
    p.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    p.add_argument("--no-launch", dest="allow_launch", action="store_false",
                   help="token 失效时不自动启动 TRAE")
    p.add_argument("--refresh-token", action="store_true", help="只刷新 token")
    args = p.parse_args()

    if args.refresh_token:
        logger = setup_logging(args.log_file)
        ok = ensure_token(logger, allow_launch=args.allow_launch)
        return 0 if ok else 1

    return run(args.log_file, args.dry_run, args.allow_launch)


if __name__ == "__main__":
    sys.exit(main())
