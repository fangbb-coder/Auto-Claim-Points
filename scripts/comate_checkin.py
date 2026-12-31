#!/usr/bin/env python3
r"""WPS Comate 每日自动领智点（无头脚本）。

签到入口在哪
------------
WPS Comate 桌面端（Tauri）右侧顶部 banner / 头像菜单里的「每日签到领 100 智点」，
实际来自 plus.wps.cn 活动平台的 mission 1009（活动 606）：
    mission_name  【第1期】Comate每日签到领100额度
    award_name    Comate每日签到领100智点（award_key=saas_ai_credits，days=30）
    window_key    activity_benefit_sign_100_261102
    mission_type  user_count，threshold=1，每日重置

接口（逆向自 Comate 1.8.30 前端缓存 + 活动落地页 JS，并已实测）
------------------------------------------------------------------
Base: https://plus.wps.cn

列任务  GET  /ops/activity/api/v1/activities/606/missions
              → {"list":[{id,mission_name,mission_type,status,current,threshold,
                           awards_detail:[{award_name,award_key,days,...}],window_key}]}
看状态  GET  /ops/activity/api/v1/activities/606/missions/{mission_id}
              → {"id":1009,"status":"received"|"finished"|...,"current":1,"threshold":1,...}
              status=received 表示今天已领过（过了 0 点窗口重置）
领条件  POST /ops/activity/api/v1/activities/606/missions/{mission_id}/conditions   {}
              → 201 {"data":null}   （活动 JS 的 claimComateMissionAward：先 conditions 再 awards）
领奖励  POST /ops/activity/api/v1/activities/606/missions/{mission_id}/awards      {}
              → 2xx 成功；当天已领过时 400 {"code":40010002,"msg":"请勿重复领取"}
（任务没有前置操作：POST .../operates 会回 400「该任务没有前置操作」，无需调用）

鉴权  cookie: wps_sid=<WPS 登录态>     —— 实测这一条就够了（不需要 csrf / kso_sid / 额外头）。
      x-csrftoken 不带、cookie 里 csrf 不带也能 POST 成功；带上也没影响。

wps_sid 从哪来
--------------
WPS Comate 把登录态放在 WebView2 的 cookie 库里（%LOCALAPPDATA%\cn.wpscomate.comate-agent
\EBWebView\Default\Network\Cookies），但 WebView2 运行时独占锁住该文件，脚本读不到。
因此本脚本「只读扫描 WPSComate.exe 进程内存」拿 cookie（不写内存、不注入、不结束进程），
拿到后缓存到 comate_token.json（与 wps_sid 同权限），之后每天优先用缓存直接请求，
**不需要 Comate 在运行**。缓存失效 / 被 --refresh-token 时，Comate 在跑就重新扫内存拿新的。
（wps_sid 是 WPS 账号的长效登录态 cookie；过期后打开一次 WPS Comate 桌面端即刷新。）

退出码
------
    0 = 领取成功 或 今日已领取
    1 = 失败（拿不到 wps_sid / 接口业务错误 / 复核不通过）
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

# 保证同目录的 localstore 能被导入（脚本被复制到别处时也成立）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import localstore  # noqa: E402

# 保证同目录的 localstore 能被导入（脚本被复制到别处时也成立）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import localstore  # noqa: E402


HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "comate_token.json"
LOG_FILE = HERE / "comate_checkin.log"

API_BASE = "https://plus.wps.cn"
# 登录态校验用：comate 网关的 users/current（只带 wps_sid 即可；有效→200 code=0，无效→401 user not login）
USERINFO_URL = "https://comate.wps.cn/api/coserve/v1/users/current"
ACTIVITY_ID = 606
DEFAULT_MISSION_ID = 1009
MISSIONS_PATH = f"/ops/activity/api/v1/activities/{ACTIVITY_ID}/missions"
MISSION_PATH = f"/ops/activity/api/v1/activities/{ACTIVITY_ID}/missions/{{mid}}"
CONDITIONS_PATH = MISSION_PATH + "/conditions"
AWARDS_PATH = MISSION_PATH + "/awards"
AWARDS_HISTORY_PATH = MISSION_PATH + "/awards?with_history=true"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")

# 「请勿重复领取」(40010002)：当天已领过，视为已签到
ALREADY_CODES = {40010002}
ALREADY_MSG = "重复领取"

# 内存里 wps_sid 的两种形态：
#   1) WebView cookie JSON: {"domain":".wps.cn",...,"name":"wps_sid",...,"value":"V02..."}
#   2) app 发出的请求头:    cookie: wps_sid=V02...; csrf=...; kso_sid=...
SID_JSON_RE = re.compile(rb'"name"\s*:\s*"wps_sid"[^{}]{0,300}?"value"\s*:\s*"([A-Za-z0-9%._+=/-]{16,200})"')
SID_HDR_RE = re.compile(rb'wps_sid=([A-Za-z0-9%._+=/-]{16,200})')


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("comate-checkin")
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
    # 用 gmtime(UTC) 加 8h，避免主机本身是 UTC+8 时多加一遍
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


# ---- Comate 进程与内存扫描 ------------------------------------------------

def _run_ps(ps: str, timeout: int = 30) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout)
        return out.stdout or ""
    except Exception:
        return ""


def comate_candidate_pids() -> List[int]:
    """运行中的 WPSComate 主进程（优先），以及挂着 Comate 用户目录的 WebView2 进程。"""
    raw = _run_ps(
        "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'WPSComate.exe' -or "
        "($_.Name -eq 'msedgewebview2.exe' -and $_.CommandLine -like '*cn.wpscomate.comate-agent*') } | "
        "Select-Object ProcessId,Name | ConvertTo-Json -Compress")
    raw = raw.strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception:
        return []
    if isinstance(items, dict):
        items = [items]
    main, web = [], []
    for it in items:
        pid = it.get("ProcessId")
        if not isinstance(pid, int):
            continue
        (main if it.get("Name") == "WPSComate.exe" else web).append(pid)
    return main + web


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD),
                ("RegionSize", ctypes.c_size_t),
                ("State", wt.DWORD),
                ("Protect", wt.DWORD),
                ("Type", wt.DWORD)]


def _sid_candidates_from_blob(raw: bytes, out: List[str]) -> None:
    for m in SID_JSON_RE.finditer(raw):
        s = m.group(1).decode("ascii", "ignore")
        if 24 <= len(s) <= 128 and s not in out:
            out.append(s)
    # 请求头形态：json 之外还能命中
    for m in SID_HDR_RE.finditer(raw):
        s = m.group(1).decode("ascii", "ignore")
        if 24 <= len(s) <= 128 and s not in out:
            out.append(s)


def scan_memory_for_wps_sid(logger: logging.Logger) -> List[str]:
    """只读扫描 Comate 进程内存，按出现顺序返回 wps_sid 候选（纯内存，不落盘）。"""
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
    max_region = 512 * 1024 * 1024
    found: List[str] = []
    pids = comate_candidate_pids()
    if not pids:
        logger.info("WPS Comate 没在运行")
        return found
    for pid in pids:
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            addr = 0
            while addr < 0x7FFFFFFFFFFF and len(found) < 12:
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
                    while off < size and len(found) < 12:
                        want = min(chunk, size - off)
                        buf = ctypes.create_string_buffer(want)
                        got = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(
                            h, ctypes.c_void_p(base + off), buf, want, ctypes.byref(got))
                        if ok and got.value:
                            raw = buf.raw[:got.value]
                            _sid_candidates_from_blob(raw, found)
                            # 宽字符（UTF-16LE）情形：去 0 后再扫
                            if raw.count(b"\x00") > len(raw) // 4:
                                _sid_candidates_from_blob(raw.replace(b"\x00", b""), found)
                        off += want
                addr = base + size
        except Exception:
            pass
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
        if found:
            break
    return found


# ---- token 缓存 ----------------------------------------------------------

def load_cached_sid() -> Optional[str]:
    if not TOKEN_FILE.exists():
        return None
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        sid = str(d.get("wpsSid") or "")
        return sid or None
    except Exception:
        return None


def save_token_cache(sid: str) -> None:
    data = {"wpsSid": sid, "savedAt": int(time.time())}
    try:
        TOKEN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass


# ---- 接口 ---------------------------------------------------------------

def api_call(method: str, path: str, sid: str, body: Optional[bytes] = None,
             timeout: int = 30) -> Tuple[int, Optional[Any], str]:
    """返回 (http_status, json_or_None, text)。网络错误抛 ConnectionError。"""
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN",
        "Cookie": f"wps_sid={sid}",
        "Origin": "https://plus.wps.cn",
        "Referer": "https://plus.wps.cn/",
        "User-Agent": USER_AGENT,
    }
    data = None
    if method != "GET":
        headers["Content-Type"] = "application/json"
        data = body if body is not None else b"{}"
    req = urllib.request.Request(API_BASE + path, data=data, headers=headers, method=method)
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


def check_wps_sid(sid: str, timeout: int = 20) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """校验 wps_sid 是否已登录：返回 (valid, user_dict)。网络错误抛 ConnectionError。"""
    headers = {
        "Accept": "application/json",
        "Cookie": f"wps_sid={sid}",
        "User-Agent": "WPS/st=windows&sv=10.0.26300&cn=win-comate",
        "_source": "comate",
        "channelid": "3",
        "version": "1.8.30",
    }
    req = urllib.request.Request(USERINFO_URL, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            st = r.status
            text = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return False, None
    except urllib.error.URLError as e:
        raise ConnectionError(str(e.reason))
    except Exception as e:
        raise ConnectionError(f"{type(e).__name__}: {e}")
    if st != 200:
        return False, None
    try:
        js = json.loads(text)
    except Exception:
        return False, None
    if isinstance(js, dict) and js.get("code") == 0 and isinstance(js.get("data"), dict) \
            and js["data"].get("user_id"):
        return True, js["data"]
    return False, None


def get_mission(sid: str, mid: int) -> Tuple[int, Optional[Dict[str, Any]], str]:
    st, js, text = api_call("GET", MISSION_PATH.format(mid=mid), sid)
    if st == 200 and isinstance(js, dict) and ("mission_name" in js or "status" in js):
        return st, js, text
    return st, None, text


def pick_mission_id(sid: str, logger: logging.Logger) -> int:
    """从活动 606 的任务列表里挑出「每日签到领智点」任务；失败则退回常量 1009。"""
    try:
        st, js, text = api_call("GET", MISSIONS_PATH, sid)
    except ConnectionError:
        return DEFAULT_MISSION_ID
    if st != 200 or not isinstance(js, dict):
        return DEFAULT_MISSION_ID
    for m in (js.get("list") or []):
        if not isinstance(m, dict):
            continue
        name = str(m.get("mission_name") or "")
        awards = m.get("awards_detail") or []
        award_names = " ".join(str(a.get("award_name") or "") for a in awards if isinstance(a, dict))
        if ("签到" in name) or ("签到" in award_names) or ("智点" in award_names):
            mid = m.get("id")
            if isinstance(mid, int):
                return mid
    return DEFAULT_MISSION_ID


def ensure_sid(logger: logging.Logger, force_refresh: bool = False
               ) -> Optional[Tuple[str, Dict[str, Any]]]:
    """返回 (sid, user)。

    顺序：缓存 sid（除非 force_refresh）→ 扫内存拿候选 → 逐个用 users/current 校验。
    """
    if not force_refresh:
        cached = load_cached_sid()
        if cached:
            valid, user = check_wps_sid(cached)
            if valid:
                logger.info(f"使用缓存 wps_sid（有效，uid={_uid_hint(user)}）")
                return cached, user or {}
            logger.info("缓存 wps_sid 已失效（user not login），重新从 Comate 内存获取")

    # 先从客户端本地数据里找（不用启动客户端）
    for cand in localstore.cookie_candidates(localstore.wps_comate_dirs(), "wps_sid"):
        valid, user = check_wps_sid(cand)
        if valid:
            logger.info(f"从客户端本地数据取到可用 wps_sid（uid={_uid_hint(user)}）")
            save_token_cache(cand)
            return cand, user or {}

    # 先从客户端本地数据里找（不用启动客户端）
    for cand in localstore.cookie_candidates(localstore.wps_comate_dirs(), "wps_sid"):
        valid, user = check_wps_sid(cand)
        if valid:
            logger.info(f"从客户端本地数据取到可用 wps_sid（uid={_uid_hint(user)}）")
            save_token_cache(cand)
            return cand, user or {}

    # 先从客户端本地数据里找（不用启动客户端）
    for cand in localstore.cookie_candidates(localstore.wps_comate_dirs(), "wps_sid"):
        valid, user = check_wps_sid(cand)
        if valid:
            logger.info(f"从客户端本地数据取到可用 wps_sid（uid={_uid_hint(user)}）")
            save_token_cache(cand)
            return cand, user or {}

    cands = scan_memory_for_wps_sid(logger)
    if not cands:
        logger.error(
            "拿不到 wps_sid：缓存无效/缺失，且 WPS Comate 没在运行（或内存里没扫到）。"
            "请打开一次 WPS Comate 桌面端（保持登录）后重跑。")
        return None
    logger.info(f"内存里扫到 {len(cands)} 个 wps_sid 候选，逐个验证…")
    for i, sid in enumerate(cands[:6]):
        valid, user = check_wps_sid(sid)
        if valid:
            logger.info(f"候选 #{i + 1} 验证通过（len={len(sid)}, uid={_uid_hint(user)}）")
            save_token_cache(sid)
            return sid, user or {}
    logger.error("所有 wps_sid 候选都没通过登录校验")
    return None


def _uid_hint(user: Optional[Dict[str, Any]]) -> str:
    uid = str((user or {}).get("user_id") or "")
    return (uid[:4] + "****") if len(uid) > 4 else (uid or "?")


# ---- 主流程 --------------------------------------------------------------

def _chk_ok(st: int, js: Optional[Dict[str, Any]], text: str) -> bool:
    return 200 <= st < 300


def _already(st: int, js: Optional[Any], text: str) -> bool:
    if isinstance(js, dict):
        if js.get("code") in ALREADY_CODES:
            return True
        if ALREADY_MSG in str(js.get("msg") or ""):
            return True
    return "重复领取" in (text or "")


def _mission_line(m: Dict[str, Any]) -> str:
    parts = [f"id={m.get('id')}", f"name={m.get('mission_name')}",
             f"status={m.get('status')}", f"current={m.get('current')}/{m.get('threshold')}",
             f"window={m.get('window_key')}"]
    return " ".join(str(p) for p in parts)


def run(log_file: Path, dry_run: bool = False, force_refresh: bool = False) -> int:
    logger = setup_logging(log_file)
    logger.info(f"=== WPS Comate 每日签到 {beijing_day_key()} ===")

    try:
        got = ensure_sid(logger, force_refresh=force_refresh)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if not got:
        return 1
    sid, _user = got
    mid = pick_mission_id(sid, logger)
    try:
        st, mission, text = get_mission(sid, mid)
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if mission is None:
        logger.error(f"查询签到任务失败: HTTP {st} {text[:200]}")
        return 1

    logger.info("签到任务: " + _mission_line(mission))
    status = str(mission.get("status") or "")

    if status == "received":
        logger.info("今日已领取（status=received），无需重复操作")
        return 0

    if dry_run:
        logger.info(f"[dry-run] 今日未领取（status={status}），跳过 conditions/awards 调用")
        return 0

    # 1) 条件上报（活动页 claimComateMissionAward 的做法：先 conditions 再 awards）
    try:
        st, js, text = api_call("POST", CONDITIONS_PATH.format(mid=mid), sid, b"{}")
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if _chk_ok(st, js, text):
        logger.info(f"conditions 上报成功: HTTP {st} {text[:120]}")
    else:
        logger.warning(f"conditions 上报未成功（继续尝试 awards）: HTTP {st} {text[:200]}")

    # 2) 领奖励
    try:
        st, js, text = api_call("POST", AWARDS_PATH.format(mid=mid), sid, b"{}")
    except ConnectionError as e:
        logger.error(f"网络错误: {e}")
        return 2
    if _chk_ok(st, js, text):
        logger.info(f"领取请求成功: HTTP {st} {text[:200]}")
    elif _already(st, js, text):
        logger.info(f"接口返回已领取（请勿重复领取）: HTTP {st} {text[:200]}")
    else:
        logger.error(f"领取失败: HTTP {st} {text[:300]}")
        return 1

    # 3) 复核
    try:
        st, after, text = get_mission(sid, mid)
    except ConnectionError as e:
        logger.warning(f"复核时网络错误: {e}")
        return 0
    if after is not None and str(after.get("status") or "") == "received":
        logger.info("复核通过：" + _mission_line(after))
        return 0
    logger.warning(f"领取后任务状态仍不是 received: HTTP {st} {text[:200]}")
    return 1


def main() -> int:
    p = argparse.ArgumentParser(description="WPS Comate 每日签到领智点")
    p.add_argument("--log-file", type=Path, default=LOG_FILE)
    p.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    p.add_argument("--refresh-token", action="store_true",
                   help="忽略缓存 wps_sid，强制从 Comate 进程内存重新获取")
    args = p.parse_args()
    try:
        return run(args.log_file, args.dry_run, args.refresh_token)
    except SystemExit:
        raise
    except Exception as e:  # noqa
        logging.getLogger("comate-checkin").exception(f"未预期异常: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
