#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""Loomy（讯飞）每日积分签到 —— 每日登录领 2000 积分。

签到入口在哪
------------
Loomy 桌面端（v2.0.2，Electron）首页 / 侧栏的「每日积分签到」卡片。
渲染层只调 IPC：window.desktop.points.dailyCheckIn({scope:"", userId, businessDate})，
主进程是 PointsService.dailyCheckIn → PointsClient（electron/chunk-MYPSKMC3.js）。

接口（逆向自 app.asar 主进程包 + 已实测）
----------------------------------------
Workspace Base: https://loomy.xunfei.cn/api/workspace/
（resources/loomy-release.json 的 workspaceBaseUrl + 客户端固定前缀 /api/workspace/）

状态  GET  /auth/points-summary
      → {"success":true,"data":{"permanent":2480,"daily":0,
         "dailyCheckIn":{"status":"available","amount":2000,
                         "businessDate":"2026-12-27",
                         "resetsAt":"2026-12-27T16:00:00.000Z"}}}
      status == "claimed" 表示今天已领过（日切看 resetsAt，即北京时间 0 点）。
      若账号当前在团队上下文，客户端会改走 GET /team/points/balance，
      个人每日签到只在个人账号下可领（前端提示「请切换到个人账号后签到」）。

领取  POST /points/daily-check-in    body {"businessDate":"<上面返回的 businessDate>"}
      → 200 {"success":true,"data":{"dailyCheckIn":{"status":"claimed","amount":2000,...}}}
      · 同一天重复提交仍返回 200 claimed（幂等，重复跑不会多领也不报错）
      · businessDate 不是服务端当前日 → 409 {"code":"DAILY_CHECK_IN_DATE_CHANGED"}
      · 触发风控 → 409 {"code":"FREE_REWARD_VERIFICATION_REQUIRED"}，要在桌面端主窗口完成安全验证
      · 未登录/登录过期 → 401 {"code":"UNAUTHENTICATED"}

鉴权  cookie: loomy_web_session=<…>
      实测只带这一个 cookie 就够；不需要 device token / risk 头 / csrf。
      客户端会带 X-Loomy-Client: loomy-desktop/<版本> 与 Origin，脚本照带。

loomy_web_session 从哪来
------------------------
桌面端把登录态放在 Electron 会话 persist:loomy-auth 的 cookie 库里
（%USERPROFILE%\.loomy\Partitions\loomy-auth\Network\Cookies），但 Loomy 运行时
该文件被独占锁住（CreateFile 直接 ERROR_SHARING_VIOLATION，只读也打不开）。
因此本脚本「只读扫描 Loomy.exe 进程内存」拿 loomy_web_session= 后面的值
（在 network service 进程的请求头缓冲里：cookie + loomy_web_session=<540 字符> + priority…）。
不写内存、不注入、不结束进程。拿到后用 GET /auth/me 校验，缓存到 loomy_token.json
（与 cookie 同权限，已 gitignore），之后每天优先用缓存，**不需要 Loomy 在运行**。
缓存失效 / 被 --refresh-token 时，Loomy 在跑就重新扫内存拿新的。
（loomy_web_session 是 14 天 Max-Age 的会话态；过期后打开一次 Loomy 桌面端即刷新。）

businessDate 一律用接口返回的，不用本机日期：服务端按 resetsAt 日切
（resetsAt=2026-12-27T16:00:00.000Z 即北京时间 2026-12-28 00:00）。

退出码
------
    0 = 领取成功 或 今日已领取
    1 = 失败（拿不到登录态 / 接口业务错误 / 复核不通过 / 需要安全验证）
    2 = 网络问题（超时等）
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 保证同目录的 localstore 能被导入（脚本被复制到别处时也成立）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import localstore  # noqa: E402

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "loomy_token.json"
LOG_FILE = HERE / "loomy_checkin.log"

API_BASE = "https://loomy.xunfei.cn"
API_PREFIX = "/api/workspace"
ME_PATH = "/auth/me"
SUMMARY_PATH = "/auth/points-summary"
CHECKIN_PATH = "/points/daily-check-in"

COOKIE_NAME = "loomy_web_session"
CLIENT_ID = "loomy-desktop/2.0.2"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/59.236 Electron/40.8.2 Safari/537.36")

VERIFY_CODE = "FREE_REWARD_VERIFICATION_REQUIRED"
DATE_CHANGED_CODE = "DAILY_CHECK_IN_DATE_CHANGED"

# 内存里的形态：请求头缓冲把名字和值拼在一起 —
#   ...cookie<loomy_web_session>=<值><priority>u=4, i...
# 值本身是 base64url，和后面的字段名 "priority" 之间没有分隔符，靠 "priority" 截断 + 校验兜底。
COOKIE_RE = re.compile(rb"loomy_web_session=([A-Za-z0-9%_.-]{16,2000})")


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("loomy-checkin")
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


# ---- Loomy 进程与内存扫描（只读） ---------------------------------------

def _run_ps(ps: str, timeout: int = 30) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout)
        return out.stdout or ""
    except Exception:
        return ""


def loomy_pids() -> List[int]:
    """运行中的 Loomy.exe 进程，把 network service（cookie 在它内存里）排最前。"""
    raw = _run_ps(
        "Get-CimInstance Win32_Process -Filter \"Name='Loomy.exe'\" | "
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
    net, main, others = [], [], []
    for it in items:
        pid = it.get("ProcessId")
        cmd = str(it.get("CommandLine") or "")
        if not isinstance(pid, int):
            continue
        if "--utility-sub-type=network" in cmd:
            net.append(pid)
        elif "--type=" not in cmd:
            main.append(pid)
        else:
            others.append(pid)
    return net + main + others


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD),
                ("RegionSize", ctypes.c_size_t),
                ("State", wt.DWORD),
                ("Protect", wt.DWORD),
                ("Type", wt.DWORD)]


def _trim_cookie_run(run: str) -> List[str]:
    """把内存里 cookie 值后面粘着的下一个头字段名截掉，返回候选（交给 /auth/me 校验）。"""
    cands: List[str] = []
    idx = run.find("priority")
    if idx >= 16:
        cands.append(run[:idx])
    cands.append(run)
    return cands


def _cookie_candidates_from_blob(raw: bytes, out: List[str]) -> None:
    for m in COOKIE_RE.finditer(raw):
        run = m.group(1).decode("ascii", "ignore")
        for s in _trim_cookie_run(run):
            if 16 <= len(s) <= 1200 and s not in out:
                out.append(s)


def scan_memory_for_cookie(logger: logging.Logger) -> List[str]:
    """只读扫描 Loomy 进程内存，按出现顺序返回 loomy_web_session 候选（纯内存，不落盘）。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    PAGE_GUARD = 0x100
    PAGE_NOACCESS = 0x01
    k32.OpenProcess.restype = wt.HANDLE
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.ReadProcessMemory.restype = wt.BOOL

    chunk = 1 << 20
    max_region = 200 * 1024 * 1024
    max_cands = 12
    found: List[str] = []
    pids = loomy_pids()
    if not pids:
        logger.info("Loomy 没在运行")
        return found
    logger.info(f"扫描 {len(pids)} 个 Loomy 进程内存找 {COOKIE_NAME}")
    for pid in pids:
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            addr = 0
            while addr < 0x7FFFFFFFFFFF and len(found) < max_cands:
                mbi = _MBI()
                if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr),
                                          ctypes.byref(mbi), ctypes.sizeof(mbi)):
                    break
                base = mbi.BaseAddress or 0
                size = int(mbi.RegionSize)
                if size == 0:
                    break
                if (mbi.State == MEM_COMMIT
                        and not (mbi.Protect & PAGE_GUARD)
                        and not (mbi.Protect & PAGE_NOACCESS)
                        and size <= max_region):
                    off = 0
                    while off < size and len(found) < max_cands:
                        want = min(chunk, size - off)
                        buf = ctypes.create_string_buffer(want)
                        got = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(
                            h, ctypes.c_void_p(base + off), buf, want, ctypes.byref(got))
                        if ok and got.value:
                            _cookie_candidates_from_blob(buf.raw[:got.value], found)
                        off += want
                addr = base + size
        except Exception:
            pass
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
    return found


# ---- cookie 缓存 ---------------------------------------------------------

def load_cached_cookie() -> Optional[str]:
    if not TOKEN_FILE.exists():
        return None
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        val = str(d.get("cookieValue") or "").strip()
        return val or None
    except Exception:
        return None


def save_token_cache(cookie: str) -> None:
    data = {"cookieName": COOKIE_NAME, "cookieValue": cookie, "savedAt": int(time.time())}
    try:
        TOKEN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass


# ---- 接口 ---------------------------------------------------------------

def api_call(method: str, path: str, cookie: str, body: Optional[bytes] = None,
             timeout: int = 30) -> Tuple[int, Optional[Any], str]:
    """返回 (http_status, json_or_None, text)。网络错误抛 ConnectionError。"""
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cookie": f"{COOKIE_NAME}={cookie}",
        "Origin": API_BASE,
        "Referer": API_BASE + "/",
        "User-Agent": USER_AGENT,
        "x-loomy-client": CLIENT_ID,
    }
    data = None
    if method != "GET":
        headers["Content-Type"] = "application/json"
        data = body if body is not None else b"{}"
    req = urllib.request.Request(API_BASE + API_PREFIX + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", "ignore")
            status = r.status
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "ignore")
        status = e.code
    except urllib.error.URLError as e:
        raise ConnectionError(str(e.reason))
    except Exception as e:
        raise ConnectionError(f"{type(e).__name__}: {e}")
    try:
        js = json.loads(text)
    except Exception:
        js = None
    return status, js, text


def check_cookie(cookie: str, timeout: int = 20) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """校验 cookie 是否已登录：返回 (valid, user_dict)。网络错误抛 ConnectionError。"""
    st, js, _text = api_call("GET", ME_PATH, cookie, timeout=timeout)
    if st == 200 and isinstance(js, dict) and js.get("success") is True \
            and isinstance(js.get("data"), dict) and js["data"].get("userId"):
        return True, js["data"]
    return False, None


def _uid_hint(user: Optional[Dict[str, Any]]) -> str:
    uid = str((user or {}).get("userId") or "")
    return (uid[:4] + "****") if len(uid) > 4 else (uid or "?")


def ensure_cookie(logger: logging.Logger, force_refresh: bool = False
                  ) -> Optional[Tuple[str, Dict[str, Any]]]:
    """返回 (cookie, user)。

    顺序：缓存 cookie（除非 force_refresh）→ 扫 Loomy 进程内存拿候选 → 逐个用 /auth/me 校验。
    """
    if not force_refresh:
        cached = load_cached_cookie()
        if cached:
            valid, user = check_cookie(cached)
            if valid:
                logger.info(f"使用缓存 {COOKIE_NAME}（有效，uid={_uid_hint(user)}）")
                return cached, user or {}
            logger.info(f"缓存 {COOKIE_NAME} 已失效（UNAUTHENTICATED），重新从 Loomy 内存获取")

    # 先从客户端本地数据里找（不用启动客户端）
    for cand in localstore.cookie_candidates(localstore.loomy_dirs(), COOKIE_NAME):
        valid, user = check_cookie(cand)
        if valid:
            logger.info(f"从客户端本地数据取到可用 {COOKIE_NAME}（uid={_uid_hint(user)}）")
            save_token_cache(cand)
            return cand, user or {}

    cands = scan_memory_for_cookie(logger)
    if not cands:
        logger.error(
            f"拿不到 {COOKIE_NAME}：缓存无效/缺失，且 Loomy 没在运行（或内存里没扫到）。"
            "请打开一次 Loomy 桌面端（保持登录）后重跑。")
        return None
    logger.info(f"内存里扫到 {len(cands)} 个 {COOKIE_NAME} 候选，逐个验证…")
    for i, c in enumerate(cands[:12]):
        valid, user = check_cookie(c)
        if valid:
            logger.info(f"候选 #{i + 1} 验证通过（len={len(c)}, uid={_uid_hint(user)}）")
            save_token_cache(c)
            return c, user or {}
    logger.error(f"所有 {COOKIE_NAME} 候选都没通过登录校验")
    return None


# ---- 积分摘要辅助 -------------------------------------------------------

def _checkin_of(js: Optional[Any]) -> Optional[Dict[str, Any]]:
    if isinstance(js, dict) and js.get("success") is True and isinstance(js.get("data"), dict):
        dc = js["data"].get("dailyCheckIn")
        if isinstance(dc, dict):
            return dc
    return None


def _summary_line(js: Optional[Any]) -> str:
    data = (js or {}).get("data") if isinstance(js, dict) else None
    data = data if isinstance(data, dict) else {}
    dc = data.get("dailyCheckIn") if isinstance(data.get("dailyCheckIn"), dict) else {}
    return (f"businessDate={dc.get('businessDate')} status={dc.get('status')} "
            f"amount={dc.get('amount')} resetsAt={dc.get('resetsAt')} "
            f"daily={data.get('daily')} permanent={data.get('permanent')}")


# ---- 主流程 --------------------------------------------------------------

def run(log_file: Path, dry_run: bool = False, force_refresh: bool = False) -> int:
    logger = setup_logging(log_file)
    logger.info(f"=== Loomy 每日签到 {time.strftime('%Y-%m-%d %H:%M:%S')} ===")

    try:
        got = ensure_cookie(logger, force_refresh=force_refresh)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if not got:
        return 1
    cookie, _user = got

    try:
        st, js, text = api_call("GET", SUMMARY_PATH, cookie)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if st == 401:
        logger.info("查询积分返回 401，重新获取登录态后重试")
        try:
            got = ensure_cookie(logger, force_refresh=True)
        except ConnectionError as e:
            logger.error(f"网络错误: {e}")
            return 2
        if not got:
            return 1
        cookie, _user = got
        try:
            st, js, text = api_call("GET", SUMMARY_PATH, cookie)
        except ConnectionError as e:
            logger.error(f"网络错误: {e}")
            return 2
    if not (st == 200 and isinstance(js, dict) and js.get("success") is True):
        logger.error(f"查询积分失败: HTTP {st} {text[:200]}")
        return 1

    dc = _checkin_of(js)
    if not dc:
        logger.error("积分摘要里没有 dailyCheckIn 字段（可能当前是团队账号：请切换到个人账号后签到）: "
                     + text[:200])
        return 1
    logger.info("积分摘要: " + _summary_line(js))
    status = str(dc.get("status") or "")
    bdate = str(dc.get("businessDate") or "")

    if status == "claimed":
        logger.info("今日已领取（status=claimed），无需重复操作")
        return 0

    if dry_run:
        logger.info(f"[dry-run] 今日未领取（status={status}），跳过 daily-check-in 调用")
        return 0

    if not re.match(r"^\d{4}-\d{2}-\d{2}$", bdate):
        logger.error(f"积分摘要里的 businessDate 无效: {bdate!r}")
        return 1

    # 领取（最多 2 次：跨日时用新的 businessDate 重试一次）
    claimed = False
    for attempt in (1, 2):
        try:
            st, js2, text2 = api_call(
                "POST", CHECKIN_PATH, cookie,
                json.dumps({"businessDate": bdate}).encode("utf-8"))
        except ConnectionError as e:
            logger.error(f"网络错误: {e}")
            return 2
        if st == 200 and isinstance(js2, dict) and js2.get("success") is True:
            dc2 = (js2.get("data") or {}).get("dailyCheckIn") if isinstance(js2.get("data"), dict) else None
            dc2 = dc2 if isinstance(dc2, dict) else {}
            if str(dc2.get("status") or "") == "claimed":
                logger.info(f"领取请求成功: HTTP {st} businessDate={dc2.get('businessDate')} "
                            f"amount={dc2.get('amount')} status={dc2.get('status')}")
                claimed = True
                break
            logger.error(f"领取响应未确认 claimed: HTTP {st} {text2[:300]}")
            return 1
        code = js2.get("code") if isinstance(js2, dict) else None
        if st == 409 and code == DATE_CHANGED_CODE and attempt == 1:
            logger.warning(f"签到日期已变更（{DATE_CHANGED_CODE}），刷新积分摘要后用新日期重试")
            try:
                st, js, text = api_call("GET", SUMMARY_PATH, cookie)
            except ConnectionError as e:
                logger.error(f"网络错误: {e}")
                return 2
            dc = _checkin_of(js) or {}
            if str(dc.get("status") or "") == "claimed":
                logger.info("刷新后发现今日已领取，无需重复操作")
                return 0
            bdate = str(dc.get("businessDate") or "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", bdate):
                logger.error(f"刷新后的积分摘要里没有有效 businessDate: HTTP {st} {text[:200]}")
                return 1
            continue
        if code == VERIFY_CODE:
            logger.error(
                "领取需要安全验证（FREE_REWARD_VERIFICATION_REQUIRED）：请打开 Loomy 桌面端主窗口，"
                "手动点一次「每日积分签到」完成验证；之后定时任务即可自动领取")
            return 1
        if st == 401:
            logger.error("领取时登录态失效（HTTP 401）：请确认 Loomy 桌面端仍处于登录状态后重跑")
            return 1
        logger.error(f"领取失败: HTTP {st} {text2[:300]}")
        return 1

    if not claimed:
        logger.error("刷新日期后重试仍未领取成功")
        return 1

    # 复核
    try:
        st, after, text = api_call("GET", SUMMARY_PATH, cookie)
    except ConnectionError as e:
        logger.warning(f"复核时网络错误: {e}（领取请求已成功）")
        return 0
    dc_after = _checkin_of(after) or {}
    if st == 200 and str(dc_after.get("status") or "") == "claimed":
        logger.info("复核通过：" + _summary_line(after))
        return 0
    logger.warning(f"领取后积分摘要里 dailyCheckIn 仍不是 claimed: HTTP {st} {text[:200]}")
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="Loomy 每日积分签到（每日领 2000 积分）")
    p.add_argument("--log-file", type=Path, default=LOG_FILE)
    p.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    p.add_argument("--refresh-token", action="store_true",
                   help="忽略缓存 cookie，强制从 Loomy 进程内存重新获取")
    args = p.parse_args()
    try:
        return run(args.log_file, args.dry_run, args.refresh_token)
    except SystemExit:
        raise
    except Exception as e:  # noqa
        logging.getLogger("loomy-checkin").exception(f"未预期异常: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
