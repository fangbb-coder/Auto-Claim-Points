#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""7 款 AI 工具每日签到 —— 统一入口。

一条命令跑完 MiniMax Code、TRAE CN、WorkBuddy、Qoder CN、WPS Comate、
WPS 灵犀、Loomy 的每日签到领积分。每个产品是一个独立脚本，本入口负责
按顺序调度、汇总结果、给出统一退出码。

用法：
    python scripts/checkin.py            # 全部领取
    python scripts/checkin.py --dry-run  # 只查状态不领取
    python scripts/checkin.py --only loomy,trae
    python scripts/checkin.py --list     # 看支持哪些产品
    python scripts/checkin.py --json     # 机器可读结果

退出码：0 全部成功或今日已领 · 1 有产品失败 · 2 仅网络类失败
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LOG_DIR = ROOT / "logs"


class Product:
    def __init__(self, key: str, name: str, script: str, site: str, reward: str,
                 log_style: str = "file"):
        self.key = key
        self.name = name
        self.script = script
        self.site = site
        self.reward = reward
        # file: 用 --log-file 传单个日志文件；dir: 用 --log-dir 传目录
        self.log_style = log_style


PRODUCTS: List[Product] = [
    Product("minimax_code", "MiniMax Code", "minimax_code_checkin.py",
            "agent.minimaxi.com", "400 积分（第 4/7 天 1000）", "dir"),
    Product("trae", "TRAE CN", "trae_checkin.py",
            "api.trae.cn", "100 积分"),
    Product("workbuddy", "WorkBuddy", "workbuddy_checkin.py",
            "www.workbuddy.cn", "100 积分（连签有额外奖励）"),
    Product("qoder", "Qoder CN", "qoder_checkin.py",
            "openapi.qoder.com.cn（权益中心）", "100 Credits"),
    Product("comate", "WPS Comate", "comate_checkin.py",
            "plus.wps.cn（活动 606 / 任务 1009）", "100 智点"),
    Product("lingxi", "WPS 灵犀", "lingxi_checkin.py",
            "lingxi.wps.cn", "100 智点（连签 7 天一轮）"),
    Product("loomy", "Loomy", "loomy_checkin.py",
            "loomy.xunfei.cn", "2000 积分"),
]

PRODUCT_MAP = {p.key: p for p in PRODUCTS}


def beijing_day_key() -> str:
    """北京时间当天日期（按 UTC 计算 +8 小时，与本机时区设置无关）。"""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


def tail(text: str, lines: int = 2) -> str:
    keep = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return " | ".join(keep[-lines:]) if keep else "(无输出)"


def run_product(product: Product, dry_run: bool, timeout: int) -> Dict[str, Any]:
    script = HERE / product.script
    if not script.exists():
        return {"key": product.key, "name": product.name, "exit": 1, "ok": False,
                "message": f"缺少脚本 {product.script}"}
    args = [sys.executable, str(script)]
    if dry_run:
        args.append("--dry-run")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if product.log_style == "dir":
        args += ["--log-dir", str(LOG_DIR)]
    else:
        args += ["--log-file", str(LOG_DIR / f"{product.key}.log")]
    try:
        proc = subprocess.run(args, cwd=str(HERE), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"key": product.key, "name": product.name, "exit": 2, "ok": False,
                "message": f"超时（>{timeout}s）"}
    except Exception as e:  # noqa
        return {"key": product.key, "name": product.name, "exit": 1, "ok": False,
                "message": f"启动失败: {type(e).__name__}: {e}"}
    output = (proc.stdout or "") + (proc.stderr or "")
    code = proc.returncode
    if code not in (0, 1, 2):
        code = 1
    return {"key": product.key, "name": product.name, "exit": code, "ok": code == 0,
            "message": tail(output)}


def main() -> int:
    ap = argparse.ArgumentParser(description="7 款 AI 工具每日签到（统一入口）")
    ap.add_argument("--all", action="store_true", help="全部产品（默认）")
    ap.add_argument("--list", action="store_true", help="列出支持的产品")
    ap.add_argument("--only", help="只跑指定产品（逗号分隔 key）")
    ap.add_argument("--dry-run", action="store_true", help="只查状态不领取")
    ap.add_argument("--timeout", type=int, default=300, help="单个产品超时秒数")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args()

    if args.list:
        rows = [{"key": p.key, "name": p.name, "site": p.site, "reward": p.reward}
                for p in PRODUCTS]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print(f"{'产品':<16}{'站点':<34}{'每日积分'}")
            for r in rows:
                print(f"{r['name']:<16}{r['site']:<34}{r['reward']}")
        return 0

    only = {k.strip() for k in args.only.split(",")} if args.only else None
    if only:
        unknown = [k for k in only if k not in PRODUCT_MAP]
        if unknown:
            print("[runner] 未知产品 key: " + ", ".join(unknown))
            return 1
        targets = [p for p in PRODUCTS if p.key in only]
    else:
        targets = list(PRODUCTS)

    print(f"=== AI 工具每日签到 {beijing_day_key()} ===")
    results = []
    for p in targets:
        res = run_product(p, args.dry_run, args.timeout)
        results.append(res)
        mark = "OK " if res["ok"] else "ERR"
        print(f"[{mark}] {res['name']:<14} exit={res['exit']}  {res['message']}")

    failed = [r for r in results if not r["ok"]]
    net_only = bool(failed) and all(r["exit"] == 2 for r in failed)
    exit_code = 1 if failed and not net_only else (2 if failed else 0)
    if args.json:
        print(json.dumps({"exit": exit_code, "results": results}, ensure_ascii=False, indent=2))
    print(f"=== 结束：成功 {len(results) - len(failed)}/{len(results)}，失败 {len(failed)}，"
          f"退出码 {exit_code} ===")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())