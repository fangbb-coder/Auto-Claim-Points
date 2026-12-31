#!/usr/bin/env python3
"""MiniMax Code 每日签到脚本（Windows / 桌面端）。

默认走 **API 直连**（mcode_api.py）：读桌面端 MiniMax Code 的登录态
accessToken，调用站点的 signin/status + signin/claim。
API 路径不可用时，自动回退到老的 **Playwright UI** 路径（需手工导 cookie）。

为什么改成 API 优先（2026-11-24）：
UI 路径从 2026-09-22 起每天失败 —— 站点改版后用户菜单里没有「每日签到」
菜单项，且手工导出的 cookie 里 `_token` 已于 2026-10-20 过期。
API 路径不依赖页面结构，也不依赖手工导 cookie，站点改版不会失效。

退出码（两条路径一致）：
    0 = 签到成功或今日已签到
    1 = 失败（登录态失效 / 找不到签到入口）
    2 = 需要重试（网络 / 超时）
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

# 保证同目录的 mcode_api 能被导入（脚本被复制到别处时也成立）
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Playwright 只用于「路径 B:UI 回退」；API 直连路径完全不依赖它。
# 做成可选导入，是为了让 OS 级计划任务可以用任意纯标准库 Python 运行
#（2026-12-23：Windows 计划任务用的解释器未必装了 playwright）。
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    PLAYWRIGHT_AVAILABLE = True
except Exception:  # pragma: no cover
    sync_playwright = None

    class PWTimeout(Exception):
        """playwright 缺失时的占位异常。"""

    PLAYWRIGHT_AVAILABLE = False


# ---- 配置（也接受环境变量覆盖） -----------------------------------------

DEFAULT_URL = "https://agent.minimaxi.com/"
DEFAULT_COOKIE_FILE = Path.home() / ".mcode-checkin" / "cookies.json"
DEFAULT_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

# 默认从主页开始;脚本会自动关弹窗、全页面搜索签到按钮
CHECKIN_URL = "https://agent.minimaxi.com/"

# 关闭"更新已来 / What's New"等弹窗的 selector
POPUP_CLOSE_SELECTORS = [
    "button[aria-label='close']",
    "button[aria-label='Close']",
    "button[aria-label='关闭']",
    "[role='dialog'] button[aria-label='close']",
    "[role='dialog'] [aria-label='close']",
    "button:has-text('知道了')",
    "button:has-text('稍后再说')",
    "button:has-text('稍后')",
    "button:has-text('Skip')",
    # MiniMax Code 的"What's New"弹窗:右上角 X (svg)
    "[role='dialog'] svg",
]

# 签到按钮的 selector fallback 列表，按顺序尝试。
# 覆盖常见的中英文文案 + 测试 id + aria-label 形式。
CHECKIN_BUTTON_SELECTORS = [
    # 文本匹配（Playwright 支持 :has-text 和 :text-is）
    "button:has-text('签到')",
    "button:has-text('领取')",
    "button:has-text('立即签到')",
    "button:has-text('去签到')",
    "button:has-text('每日签到')",
    "button:has-text('签到领')",
    "button:has-text('今日签到')",
    "a:has-text('签到')",
    "a:has-text('领取')",
    "button:has-text('Check in')",
    "button:has-text('Check-in')",
    "[role='button']:has-text('签到')",
    "[role='button']:has-text('领取')",
    # 测试属性
    "[data-testid='checkin-btn']",
    "[data-testid='daily-checkin-btn']",
    "[data-testid='check-in']",
    # aria-label
    "button[aria-label*='签到']",
    "button[aria-label*='Check in']",
    "button[aria-label*='check-in']",
]

# 已签到提示文本（出现任一即视为今日已签到）
CHECKED_IN_INDICATORS = [
    "已签到",
    "今日已签到",
    "已领取",
    "Checked in",
    "Today",
]


# ---- 日志 --------------------------------------------------------------

def setup_logging(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "checkin.log"
    logger = logging.getLogger("mcode-checkin")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_h = logging.FileHandler(log_file, encoding="utf-8")
    file_h.setFormatter(fmt)
    logger.addHandler(file_h)
    # 同时输出到 stdout，便于 systemd journal 收集
    stream_h = logging.StreamHandler(sys.stdout)
    stream_h.setFormatter(fmt)
    logger.addHandler(stream_h)
    return logger


# ---- 登录态校验 -------------------------------------------------------

def is_logged_in(page) -> bool:
    """粗略判断当前页面是否处于登录态。

    规则:
    - URL 在 /sign-in /login /signup → 未登录
    - 页面上同时有「Sign in / 登录」按钮 **且** 没有工作区内容 → 未登录
    - 其他 → 已登录（MiniMax Code 主页有「新建任务 / Mavis / Plus Plan」等都是已登录标志）
    """
    url = page.url.lower()
    if "/sign-in" in url or "/login" in url or "/signup" in url:
        return False

    body_text = page.text_content("body") or ""

    # 工作区内容标识（已登录才看得到）
    workspace_markers = (
        "新建任务", "New task", "Mavis",
        "Plus Plan", "Plus会员", "Plus 会员",
        "方保斌",  # 用户自己的名字
    )
    has_workspace = any(marker in body_text for marker in workspace_markers)

    # 登录按钮标识
    signin_btn_count = page.locator(
        "button:has-text('Sign in'), button:has-text('登录'), "
        "button:has-text('Log in'), a:has-text('登录'), a:has-text('Sign in')"
    ).count()

    # 同时有登录按钮 + 没有工作区 → 未登录
    if signin_btn_count > 0 and not has_workspace:
        return False

    return True


def close_popups(page, logger: logging.Logger) -> None:
    """尝试关闭 What's New / 更新已来 等弹窗。

    多种 selector fallback + ESC 兜底;不影响不存在弹窗的情况。
    """
    for selector in POPUP_CLOSE_SELECTORS:
        try:
            elements = page.locator(selector)
            if elements.count() == 0:
                continue
            # 只点可见的
            for i in range(min(elements.count(), 3)):
                el = elements.nth(i)
                if el.is_visible(timeout=500):
                    try:
                        el.click(timeout=1500)
                        page.wait_for_timeout(500)
                        logger.info(f"关闭弹窗: {selector}")
                        return
                    except Exception:
                        continue
        except Exception:
            continue
    # 兜底:ESC 关弹窗
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass


def _save_screenshot(page, log_dir: Path, prefix: str) -> None:
    """保存 full page 截图,失败时静默。"""
    try:
        screenshot = log_dir / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}.png"
        page.screenshot(path=str(screenshot), full_page=True)
        logging.getLogger("mcode-checkin").error(f"截图已保存: {screenshot}")
    except Exception:
        pass


# 用户菜单(头像下拉)的常见 selector — 用来打开"设置/账户"
USER_MENU_SELECTORS = [
    # 文字标识 — 包含用户名方保斌或 Plan 字样
    "text=方保斌",
    "text=Plus Plan",
    "text=Plus 会员",
    # 视觉 — 头像通常是 button 角色在左下角
    "[aria-label*='account']",
    "[aria-label*='Account']",
    "[aria-label*='用户']",
    "[aria-label*='avatar']",
    "[aria-label*='Avatar']",
    "button[class*='avatar']",
    "[class*='avatar']",
    # 通用:右下/左下角的用户区按钮
    "button:has-text('方保斌')",
    "button:has-text('Plus Plan')",
]


def try_open_user_menu(page, logger: logging.Logger) -> bool:
    """尝试点击用户头像菜单,让"设置/账户"菜单项可见。

    返回 True 表示成功打开了某个菜单,False 表示没找到用户菜单。
    注意:不点菜单里的具体项目,只打开菜单(让后续 selector 能找到签到)。
    """
    # 优先策略:用 JS 找包含"方保斌"或"Plus Plan"的最近 button 祖先,点它
    try:
        opened = page.evaluate("""() => {
            // 找包含用户名或 Plus Plan 文字的可点击祖先
            const candidates = ['方保斌', 'Plus Plan', 'Plus 会员'];
            for (const text of candidates) {
                // 遍历所有 element，找包含该文字的
                const all = document.querySelectorAll('*');
                for (const el of all) {
                    if (el.children.length > 5) continue;  // 跳过太顶层的容器
                    if (el.textContent && el.textContent.includes(text)) {
                        // 找最近的 button 或 a 或 [role=button] 祖先
                        let target = el;
                        for (let i = 0; i < 6 && target; i++) {
                            if (target.tagName === 'BUTTON' ||
                                target.tagName === 'A' ||
                                target.getAttribute('role') === 'button' ||
                                target.onclick ||
                                target.style.cursor === 'pointer') {
                                target.click();
                                return target.tagName + ':' + (target.className || '').slice(0, 50);
                            }
                            target = target.parentElement;
                        }
                    }
                }
            }
            return null;
        }""")
        if opened:
            page.wait_for_timeout(800)
            logger.info(f"打开用户菜单 (JS): {opened}")
            return True
    except Exception as e:
        logger.debug(f"JS 点击用户菜单失败: {e}")

    # fallback:常规 selector 列表
    for selector in USER_MENU_SELECTORS:
        try:
            elements = page.locator(selector)
            if elements.count() == 0:
                continue
            for i in range(min(elements.count(), 3)):
                el = elements.nth(i)
                if el.is_visible(timeout=500):
                    try:
                        el.click(timeout=1500)
                        page.wait_for_timeout(800)
                        logger.info(f"打开用户菜单: {selector}")
                        return True
                    except Exception:
                        continue
        except Exception:
            continue
    return False


def try_sidebar_menus(page, logger: logging.Logger) -> bool:
    """尝试点击侧栏里的可疑菜单(资产/定时/设置)。

    中英文站可能在侧栏放"资产"(积分中心)或"定时"(任务)入口。
    返回 True 表示点过任何一项。
    """
    # 按可疑度排序
    candidates = [
        "button:has-text('资产')",
        "button:has-text('定时')",
        "button:has-text('设置')",
        "button:has-text('积分')",
        "a:has-text('资产')",
        "a:has-text('积分中心')",
        "a:has-text('签到')",
    ]
    clicked_any = False
    for selector in candidates:
        try:
            el = page.locator(selector).first
            if el.count() == 0 or not el.is_visible(timeout=500):
                continue
            el.click(timeout=2000)
            page.wait_for_timeout(1500)
            clicked_any = True
            logger.info(f"侧栏点击: {selector}")
            # 检查新页面是否有签到入口
            body = page.text_content("body") or ""
            if any(ind in body for ind in ["签到", "Check in", "积分", "签到领"]):
                logger.info("新页面包含签到相关文字")
                return clicked_any
        except Exception as e:
            logger.debug(f"侧栏点击 {selector} 失败: {e}")
            continue
    return clicked_any


def dump_clickables(page, logger: logging.Logger) -> None:
    """诊断:把所有可见的 button / a 文本列到日志,方便定位签到按钮。"""
    try:
        items = page.evaluate("""() => {
            const out = [];
            const els = document.querySelectorAll('button, a, [role="button"]');
            for (const el of els) {
                if (!el.offsetParent && el.offsetParent !== null) continue;
                const text = (el.textContent || '').trim().slice(0, 50);
                const aria = el.getAttribute('aria-label') || '';
                const href = el.getAttribute('href') || '';
                if (text || aria) {
                    out.push(`${el.tagName} text="${text}" aria="${aria}" href="${href.slice(0, 40)}"`);
                }
            }
            return out.slice(0, 80);  // 限制数量
        }""")
        logger.info("=== 页面可点击元素 (前 80) ===")
        for item in items:
            logger.info(f"  {item}")
        logger.info("=== END ===")
    except Exception as e:
        logger.warning(f"dump_clickables 失败: {e}")


# ---- 签到主逻辑 ------------------------------------------------------

def run_checkin(
    url: str,
    cookie_file: Path,
    log_dir: Path,
    dry_run: bool = False,
    use_api: bool = True,
) -> int:
    """返回 0=成功(签到或已签到), 1=失败(cookie 失效等), 2=需要重试(网络/超时)。"""
    logger = setup_logging(log_dir)

    # === 路径 A:API 直连(优先) ===
    if use_api:
        try:
            import mcode_api
        except ImportError as e:
            logger.info(f"未找到 mcode_api 模块({e})，跳过 API 路径")
        else:
            rc = mcode_api.run_api_checkin(logger, dry_run=dry_run)
            if rc is not None:
                return rc
            logger.info("API 路径不可用，回退到 Playwright UI 路径")

    # === 路径 B:Playwright UI(回退) ===

    if not PLAYWRIGHT_AVAILABLE:
        logger.error("未安装 playwright，无法使用 UI 回退路径（API 直连路径不受影响）")
        return 1

    if not cookie_file.exists():
        logger.error(f"cookie 文件不存在: {cookie_file}")
        logger.error("请按 README 步骤从 Chrome 重新导出 cookie")
        return 1

    try:
        cookies = json.loads(cookie_file.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"cookie 文件解析失败: {e}")
        return 1

    if not isinstance(cookies, list) or not cookies:
        logger.error("cookie 文件格式错误：应为 cookie 对象列表")
        return 1

    logger.info(f"加载 {len(cookies)} 条 cookie，准备访问 {url}")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/130.0 Safari/537.36"
                ),
            )
            try:
                context.add_cookies(cookies)
            except Exception as e:
                logger.error(f"添加 cookie 失败: {e}")
                logger.error("cookie 中可能包含 Playwright 不接受的字段（如 sameSite），"
                             "可手工编辑 cookies.json 删除多余字段")
                return 1

            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except PWTimeout:
                logger.error("页面加载超时")
                return 2
            except Exception as e:
                logger.error(f"页面访问失败: {e}")
                return 2

            # 给 SPA 一点时间渲染
            page.wait_for_timeout(2000)

            # 先尝试关闭"更新已来 / What's New"等弹窗
            close_popups(page, logger)

            if not is_logged_in(page):
                logger.error("页面未处于登录态：cookie 可能已过期")
                logger.error(f"当前 URL: {page.url}")
                # 失败时保存截图供排查
                screenshot = log_dir / f"fail-{datetime.now():%Y%m%d-%H%M%S}.png"
                try:
                    page.screenshot(path=str(screenshot), full_page=True)
                    logger.error(f"截图已保存: {screenshot}")
                except Exception:
                    pass
                return 1

            # === 核心流程:打开用户菜单 → 点"每日签到" → 签到 ===
            # 1) 强制点左下角用户名(mouse.click 而不是 selector — 用户区不是 button 元素)
            page.mouse.click(37, 749)
            page.wait_for_timeout(800)

            # 2) JS 找菜单里的"每日签到"文字,得到精确屏幕坐标
            daily_rect = page.evaluate("""() => {
                for (const el of document.querySelectorAll('*')) {
                    const t = (el.textContent || '').trim();
                    if (t === '每日签到' && el.children.length === 0 && el.offsetParent) {
                        const r = el.getBoundingClientRect();
                        return {x: r.x + r.width/2, y: r.y + r.height/2};
                    }
                }
                return null;
            }""")
            if not daily_rect:
                logger.error("用户菜单打开后未找到'每日签到'菜单项")
                dump_clickables(page, logger)
                page.mouse.click(640, 400)  # 点页面中间关菜单
                page.wait_for_timeout(300)
                _save_screenshot(page, log_dir, "no-daily-menu")
                return 1
            logger.info(f"找到菜单项'每日签到' @ ({daily_rect['x']:.0f}, {daily_rect['y']:.0f})")

            # 3) 点"每日签到" → 签到面板出现
            page.mouse.click(daily_rect["x"], daily_rect["y"])
            page.wait_for_timeout(2000)

            # 4) 检查是否已签到（面板里"今日已签到"按钮变灰）
            body_text = page.text_content("body") or ""
            if any(ind in body_text for ind in CHECKED_IN_INDICATORS):
                logger.info("今日已签到，无需重复操作")
                return 0

            # 5) 没签到 → 找签到按钮并点
            clicked = False
            for selector in CHECKIN_BUTTON_SELECTORS:
                try:
                    btn = page.locator(selector).first
                    if btn.count() == 0 or not btn.is_visible(timeout=500):
                        continue
                    # 跳过 disabled 按钮（已签到状态）
                    if btn.is_disabled():
                        logger.info(f"按钮已 disabled: {selector}")
                        continue
                    if dry_run:
                        logger.info(f"[dry-run] 找到签到按钮: {selector}")
                        clicked = True
                        break
                    btn.click(timeout=5000)
                    clicked = True
                    logger.info(f"已点击签到按钮: {selector}")
                    break
                except Exception:
                    continue

            if not clicked:
                logger.error("签到面板已打开，但没找到可点击的签到按钮")
                dump_clickables(page, logger)
                _save_screenshot(page, log_dir, "nobtn")
                return 1

            # 6) 等签到完成
            page.wait_for_timeout(3000)
            body_text_after = page.text_content("body") or ""
            if any(ind in body_text_after for ind in CHECKED_IN_INDICATORS):
                logger.info("签到完成，积分已到账")
            else:
                logger.info("签到动作已执行（无法确认积分到账，建议肉眼复查）")

            return 0

    except Exception as e:
        logger.exception(f"未捕获异常: {e}")
        return 2
    finally:
        try:
            context.close()
            browser.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniMax Code 每日签到")
    parser.add_argument("--url", default=DEFAULT_URL,
                        help=f"签到页 URL（默认: {DEFAULT_URL}）")
    parser.add_argument("--cookie-file", type=Path, default=DEFAULT_COOKIE_FILE,
                        help=f"cookie JSON 文件路径（默认: {DEFAULT_COOKIE_FILE}）")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR,
                        help=f"日志目录（默认: {DEFAULT_LOG_DIR}）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只检查不点击（验证 cookie 与 selector）")
    parser.add_argument("--no-api", dest="use_api", action="store_false",
                        help="跳过 API 路径，只用 Playwright UI 路径（调试用）")
    args = parser.parse_args()
    return run_checkin(args.url, args.cookie_file, args.log_dir, args.dry_run,
                        use_api=args.use_api)


if __name__ == "__main__":
    sys.exit(main())