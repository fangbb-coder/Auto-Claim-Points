#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WPS 灵犀 (WPS Copilot) 每日签到 —— 领 100 智点。

接口逆向自 WPS 灵犀 2.0.3 桌面端的渲染进程包
  %LOCALAPPDATA%\Programs\lingxi-desktop\resources\app.asar
  → desktop-renderer-dist/assets/index-*.js  (任务中心 TaskCenter)

    GET  https://lingxi.wps.cn/api/public/v1/growth_plan
         ?include=login_reward&entry_scope=lingxi_client
         → data.login_reward[] 里 task_key == "daily_check_in"
           status / reward_amount
    POST https://lingxi.wps.cn/api/public/v1/tasks/daily_check_in/claim
         → {result:"ok", data:{total_claimed_credits, extra:{today_reward}}, ...}

鉴权：同源 cookie，wps_sid 即可（实测不需要 csrf / kso_sid / 其他头）。
wps_sid 与 WPS Comate 是同一个 WPS 账号 cookie，因此：
  1) 先读自己的缓存 lingxi_token.json
  2) 再读 Comate 的缓存 comate_token.json（只读，共用账号）
  3) 都没有时，只读扫描 WPS 灵犀.exe / WPSComate.exe 进程内存取

退出码：0 = 签到成功或今日已签到 · 1 = 失败 · 2 = 网络/超时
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
from typing import Any, List, Optional, Tuple

# 保证同目录的 localstore 能被导入（脚本被复制到别处时也成立）
sys.path.insert(0, str(Path(__file__).resolve().parent))
import localstore  # noqa: E402

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "lingxi_token.json"
COMATE_TOKEN_FILE = HERE / "comate_token.json"
LOG_FILE = HERE / "lingxi_checkin.log"

API_BASE = "https://lingxi.wps.cn"
GROWTH_PLAN_PATH = "/api/public/v1/growth_plan"
TASKS_PATH = "/api/public/v1/tasks"
CLAIM_PATH = f"{TASKS_PATH}/daily_check_in/claim"
TASK_KEY = "daily_check_in"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

SID_JSON_RE = re.compile(rb'"name"\s*:\s*"wps_sid"[^{}]{0,300}?"value"\s*:\s*"([A-Za-z0-9%._+=/-]{16,200})"')
SID_HDR_RE = re.compile(rb'wps_sid=([A-Za-z0-9%._+=/-]{16,200})')

ALREADY_HINTS = ("已签到", "已领取", "重复", "already", "claimed")


# ---- 日志 ---------------------------------------------------------------

def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("lingxi-checkin")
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
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


# ---- 进程与内存扫描（只读） ---------------------------------------------

def _run_ps(ps: str, timeout: int = 30) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout)
        return out.stdout or ""
    except Exception:
        return ""


def lingxi_candidate_pids() -> List[int]:
    """运行中的 WPS 灵犀 主进程 / 渲染进程，以及 Comate 主进程（同一个账号 cookie）。"""
    raw = _run_ps(
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -eq 'WPS 灵犀.exe' -or $_.Name -eq 'WPSComate.exe' } | "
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
    pids = []
    for it in items:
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


def _sid_candidates_from_blob(raw: bytes, out: List[str]) -> None:
    for rx in (SID_JSON_RE, SID_HDR_RE):
        for m in rx.finditer(raw):
            s = m.group(1).decode("ascii", "ignore")
            if 24 <= len(s) <= 128 and s not in out:
                out.append(s)


def scan_memory_for_wps_sid(logger: logging.Logger) -> List[str]:
    """只读扫描进程内存，按出现顺序返回 wps_sid 候选（纯内存，不落盘）。"""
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
    pids = lingxi_candidate_pids()
    if not pids:
        logger.info("WPS 灵犀 / WPS Comate 都没在运行")
        return found
    logger.info("扫描 %d 个候选进程内存找 wps_sid", len(pids))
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


# ---- token 缓存 ---------------------------------------------------------

def _read_sid_file(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        sid = str(d.get("wpsSid") or "").strip()
        return sid or None
    except Exception:
        return None


def load_cached_sid() -> Optional[str]:
    return _read_sid_file(TOKEN_FILE)


def load_comate_sid() -> Optional[str]:
    return _read_sid_file(COMATE_TOKEN_FILE)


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
             timeout: int = 30, params: Optional[str] = None) -> Tuple[int, Optional[Any], str]:
    """返回 (http_status, json_or_None, text)。网络错误抛 ConnectionError。"""
    url = API_BASE + path + (("?" + params) if params else "")
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cookie": f"wps_sid={sid}",
        "Origin": API_BASE,
        "Referer": API_BASE + "/",
        "User-Agent": USER_AGENT,
        "X-Biz-Type": "lingxi",
        "X-Client-Channel": "lingxiapp",
    }
    data = None
    if method != "GET":
        headers["Content-Type"] = "application/json"
        data = body if body is not None else b"{}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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


def _envelope_ok(js: Any) -> bool:
    return isinstance(js, dict) and js.get("result") == "ok"


def fetch_status(sid: str, timeout: int = 30) -> Tuple[int, Optional[Any], str]:
    params = "include=login_reward&entry_scope=lingxi_client"
    return api_call("GET", GROWTH_PLAN_PATH, sid, timeout=timeout, params=params)


def find_login_reward(js: Any) -> Optional[dict]:
    if not isinstance(js, dict):
        return None
    data = js.get("data")
    if not isinstance(data, dict):
        return None
    rewards = data.get("login_reward")
    if not isinstance(rewards, list):
        return None
    for r in rewards:
        if isinstance(r, dict) and r.get("task_key") == TASK_KEY:
            return r
    return None


def check_login(sid: str, timeout: int = 30) -> Tuple[bool, Optional[dict], str]:
    """校验 cookie 并取签到状态。返回 (valid, reward_dict, note)。"""
    st, js, text = fetch_status(sid, timeout=timeout)
    if st == 401 or st == 403:
        return False, None, f"HTTP {st} 未登录"
    if not _envelope_ok(js):
        hint = js.get("hint") if isinstance(js, dict) else None
        return False, None, f"HTTP {st} result!=ok hint={hint} body={text[:200]}"
    r = find_login_reward(js)
    if r is None:
        return False, None, f"HTTP {st} 响应里没有 {TASK_KEY} 任务: {text[:200]}"
    return True, r, f"HTTP {st}"


def already_claimed(reward: dict) -> bool:
    """今日是否已领。

    status = claimed / claimable；period_key 是当天那一期的日期(YYYYMMDD)。
    status=claimed 但 period_key 不是今天 → 说明那是昨天那一期，今天还没领。
    """
    status = str(reward.get("status") or "").lower()
    period = str(reward.get("period_key") or "")
    today_key = beijing_day_key().replace('-', '')
    if period and period != today_key:
        return False
    if "claim" in status and "claimed" not in status and "unclaim" not in status:
        return False
    return status in ("claimed", "done", "finished", "received") or bool(reward.get("claimed"))


def claim(sid: str, timeout: int = 30) -> Tuple[int, Optional[Any], str]:
    return api_call("POST", CLAIM_PATH, sid, body=b"{}", timeout=timeout)


# ---- 主流程 -------------------------------------------------------------

def ensure_sid(logger: logging.Logger, force_refresh: bool = False) -> Optional[str]:
    """拿一个可用的 wps_sid：缓存 → Comate 缓存 → 扫内存。"""
    if not force_refresh:
        for src_name, getter in (("本脚本缓存", load_cached_sid),
                                 ("Comate 缓存", load_comate_sid)):
            sid = getter()
            if not sid:
                continue
            ok, reward, note = check_login(sid)
            if ok:
                logger.info("使用%s的 wps_sid（%s）", src_name, note)
                return sid
            logger.warning("%s的 wps_sid 不可用：%s", src_name, note)

    # 先从客户端本地数据里找（不用启动客户端）
    for cand in localstore.cookie_candidates(localstore.wps_lingxi_dirs(), "wps_sid"):
        ok, reward, note = check_login(cand)
        if ok:
            logger.info("从客户端本地数据取到可用 wps_sid（%s）", note)
            save_token_cache(cand)
            return cand
        logger.warning("候选 wps_sid 不可用：%s", note)

    logger.info("从进程内存扫描 wps_sid")
    for cand in scan_memory_for_wps_sid(logger):
        ok, reward, note = check_login(cand)
        if ok:
            logger.info("从内存取到可用 wps_sid（%s）", note)
            save_token_cache(cand)
            return cand
        logger.warning("候选 wps_sid 不可用：%s", note)
    return None


def run(log_file: Path, dry_run: bool = False, force_refresh: bool = False) -> int:
    logger = setup_logging(log_file)
    logger.info("=== WPS 灵犀 每日签到 %s ===", beijing_day_key())

    sid = ensure_sid(logger, force_refresh=force_refresh)
    if not sid:
        logger.error("拿不到可用的 wps_sid")
        logger.error("请打开一次 WPS 灵犀 桌面端（保持登录）后重跑")
        return 1

    ok, reward, note = check_login(sid)
    if not ok:
        logger.error("查询签到状态失败：%s", note)
        return 1

    logger.info("状态: status=%s reward=%s period_key=%s claimed_at=%s %s",
                reward.get("status"), reward.get("reward_amount"),
                reward.get("period_key"), reward.get("claimed_at"), note)

    if already_claimed(reward):
        logger.info("今日已签到，无需重复操作")
        return 0

    if dry_run:
        logger.info("[dry-run] 检测到可领取，跳过 claim")
        return 0

    st, js, text = claim(sid)
    if st == 401 or st == 403:
        logger.error("领取被拒 HTTP %s（wps_sid 失效）", st)
        return 1
    if not _envelope_ok(js):
        hint = js.get("hint") if isinstance(js, dict) else None
        if hint and any(k in str(hint).lower() for k in ALREADY_HINTS):
            logger.info("接口提示已领取：%s", hint)
            return 0
        logger.error("领取失败 HTTP %s result=%s hint=%s",
                     st, js.get("result") if isinstance(js, dict) else None, hint)
        return 1

    data = js.get("data") or {}
    extra = data.get("extra") or {}
    today_reward = extra.get("today_reward")
    total = data.get("total_claimed_credits")
    logger.info("签到领取成功: today_reward=%s total_claimed_credits=%s",
                today_reward, total)
    days = extra.get("check_in_days") or []
    if days:
        seg = ", ".join("D%s=%s/%s" % (d.get("day"), d.get("reward"), d.get("status"))
                        for d in days if isinstance(d, dict))
        logger.info("连签进度(7 天一轮): %s", seg)

    ok2, reward2, note2 = check_login(sid)
    if ok2:
        logger.info("复核: status=%s reward=%s", reward2.get("status"),
                    reward2.get("reward_amount"))
        if not already_claimed(reward2):
            logger.warning("复核后仍未显示已签到")
            return 1
    else:
        logger.warning("复核失败：%s", note2)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="WPS 灵犀每日签到")
    ap.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    ap.add_argument("--refresh-token", action="store_true", help="忽略缓存强制扫内存")
    ap.add_argument("--log-file", default=str(LOG_FILE))
    args = ap.parse_args()

    try:
        return run(Path(args.log_file), dry_run=args.dry_run,
                   force_refresh=args.refresh_token)
    except ConnectionError as e:
        print(f"[lingxi] 网络问题：{e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"[lingxi] 未捕获异常：{type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
