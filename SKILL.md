---
name: ai-daily-checkin
display_name: 7款AI 工具每日签到
display_name_en: 7 AI Apps Daily Check-in
description: 批量调用 7 款 AI 桌面工具的每日签到接口领取积分——MiniMax Code、TRAE CN、WorkBuddy、Qoder CN、WPS Comate、WPS 灵犀、Loomy（讯飞）；接口直连不模拟点击，登录状态自动取自本机已安装的客户端，使用者零手工配置；用户说"帮我签到""每日签到""领积分""签到一下""check-in""claim daily credits"时使用。
description_zh: 一条命令跑完 MiniMax Code、TRAE CN、WorkBuddy、Qoder CN、WPS Comate、WPS 灵犀、Loomy（讯飞）共 7 款 AI 工具的每日签到领积分；接口直连不模拟点击、登录状态自动取自本机客户端且仅存本机、幂等可重复执行、可配定时任务。
description_en: One command claims the daily check-in credits of 7 AI desktop tools — MiniMax Code, TRAE CN, WorkBuddy, Qoder CN, WPS Comate, WPS LingXi, and Loomy (iFlytek) — via direct API calls; each product's login state is picked up automatically from the desktop client installed on the same machine; idempotent and schedulable.
allowed-tools: Bash
version: 1.2.0
examples_zh:
  - "帮我把今天的签到都跑一遍"
  - "Loomy 的每日积分签到了吗"
  - "给这些 AI 工具安排每天早上自动签到"
examples_en:
  - "Run all daily check-ins for today"
  - "Is Loomy's daily credit check-in done?"
  - "Schedule these AI tools to check in automatically every morning"
author: 方保斌
---

# 7 款 AI 工具每日签到

把 7 款 AI 桌面工具的「每日签到领积分」做成一条命令。**接口直连**（不模拟点击、
不做浏览器自动化），**登录状态自动取自本机已安装的客户端**（使用者不需要手工复制
任何 token / cookie）。

## 何时使用

- 用户说"帮我签到 / 每日签到 / 领积分 / 签到一下 / check-in"
- 用户问"今天的签到做了吗 / 某个产品签到了吗"
- 用户要把这些签到安排成每天自动执行

## 前置条件

| 项 | 要求 |
|---|---|
| Python | 3.10 及以上；核心脚本只用标准库（playwright 仅 MiniMax Code 的 UI 回退路径需要，可不装） |
| 客户端 | 本机已安装并登录对应客户端，脚本自动读取它们保存在本机的登录状态 |
| 网络 | 能访问对应产品的官方站点 |

首次使用如果某个产品提示取不到登录状态，打开一次对应客户端并确认处于登录状态，
再重跑即可；之后每天直接跑命令就行。

## 快速开始

```bash
# 1) 看支持哪些产品
python scripts/checkin.py --list

# 2) 只查状态，不领取
python scripts/checkin.py --dry-run

# 3) 正式领取
python scripts/checkin.py

# 4) 只跑一个
python scripts/checkin.py --only loomy
```

可选参数：`--only`（逗号分隔 key）、`--timeout N`（单产品超时秒，默认 300）、
`--json`（机器可读结果）。退出码：**0** 全部成功/已领取 · **1** 有产品失败 ·
**2** 仅网络类失败。

## 支持的产品

| 产品 | 站点 | 每日积分 | 登录状态来源 |
|---|---|---|---|
| MiniMax Code | agent.minimaxi.com | 400（第 4/7 天 1000） | 桌面端登录数据 |
| TRAE CN | api.trae.cn | 100 | 客户端当前会话 |
| WorkBuddy | www.workbuddy.cn | 100（连签有额外） | 客户端当前会话 + 本地登录信息 |
| Qoder CN | openapi.qoder.com.cn 权益中心 | 100 Credits | 桌面端登录数据 |
| WPS Comate | plus.wps.cn（活动 606 / 任务 1009） | 100 智点 | 桌面端本地数据 |
| WPS 灵犀 | lingxi.wps.cn | 100 智点（连签 7 天一轮） | 桌面端本地数据（与 Comate 同账号） |
| Loomy | loomy.xunfei.cn | 2000 积分 | 桌面端本地数据 |

各产品的登录状态来源、有效期与刷新方式见 `references/credentials.md`。

## 统一入口的行为

1. **逐个产品执行**：每个产品一个独立脚本，入口负责按顺序调度；
   单产品失败不影响其它产品，最后汇总成统一退出码。
2. **幂等**：当天已领时，各家接口返回的都是"已领"状态，重复跑不会多领积分。
3. **只发往官方域名**：各脚本只向对应厂商的官方域名发 HTTPS 请求。
4. **日志脱敏**：日志只记录产品、退出码与结果摘要，不打印 token / cookie 明文。
5. **凭据不入库**：token / cookie / 日志都写在本地并由 `.gitignore` 排除。

## 边界与注意

- 技能只读取**本机客户端自己保存的登录状态**，只向各产品官方域名发请求；
- 不修改客户端数据、不结束任何程序；TRAE CN 未运行时会把它启动一次再取会话；
- 不写注册表、不创建计划任务、不安装后台程序（定时执行由你自行安排）；
- 不向任何第三方地址发送数据。

## 失败处理速查

| 现象 | 原因 | 动作 |
|---|---|---|
| `拿不到 wps_sid` / `没有找到可用的登录状态` | 客户端未运行 / 未登录 | 打开一次对应客户端并登录后重跑 |
| `code=9074`（TRAE） | 设备号未就绪 | 完整启动一次客户端后重跑 |
| `今日任务尚未开放`（WPS Comate） | 当日任务还没放出 | 当天稍晚时段重跑 |
| `FREE_REWARD_VERIFICATION_REQUIRED`（Loomy） | 触发风控 | 在 Loomy 主窗口手动完成一次验证 |
| exit 2 | 网络问题 | 检查网络/代理后重跑 |

更细的排查见 `references/troubleshooting.md`。

## 定时执行

- Agent 定时任务：把 `templates/agent_cron_prompt.txt` 填进任意 Agent 的 cron（例如每天 09:05）。
- Windows 计划任务：`templates/install_windows_task.ps1`。
- 接口本身幂等，多个触发源同一天各跑一次也不会重复领取。

详见 `references/scheduling.md`。

## 延伸资料

- `references/api-endpoints.md`：7 个产品的接口、请求头、响应字段与错误码
- `references/credentials.md`：各产品的登录状态来源、有效期与更新方式
- `references/troubleshooting.md`：按现象排查
- `references/scheduling.md`：定时安排方式