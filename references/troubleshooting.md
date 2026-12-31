# 排查手册（troubleshooting）

退出码：**0** 全部成功/已领取 · **1** 有产品失败 · **2** 仅网络类失败。
日志：统一入口会把每个产品的日志写到 `logs/<产品>.log`。

## 通用排查顺序

```bash
python scripts/checkin.py --list          # 1) 看支持哪些产品
python scripts/checkin.py --dry-run       # 2) 只查状态，不领取
python scripts/checkin.py --only <key>    # 3) 单独跑一个，日志更干净
```

## 按现象定位

| 现象 | 原因 | 处理 |
|---|---|---|
| `拿不到 wps_sid`（WPS Comate / 灵犀） | 客户端没运行或没登录 | 打开一次客户端并确认已登录，再重跑 |
| `缓存 token 已过期` / `取不到 token`（TRAE） | 会话过期 | 完整启动一次 TRAE CN（等它进工作台）后重跑；脚本也会自动启动它 |
| `WorkBuddy 没在运行` | 客户端没开 | 打开一次 WorkBuddy 桌面端后重跑 |
| `code=9074`（TRAE） | 设备信息未就绪 | 客户端完整启动一次后重跑 |
| `今日任务尚未开放`（WPS Comate） | 当日任务还没放出 | 当天稍晚时段重跑；每天 09:00 前后最稳 |
| `没有找到「每天领 100 Credits」活动`（Qoder） | 活动改名或改期 | 把 `--only qoder` 的输出贴出来，看当前活动列表 |
| `DAILY_CHECK_IN_DATE_CHANGED`（Loomy） | 跨 0 点，日期变了 | 重新跑一次即可（脚本每次都重新读取最新 `businessDate`） |
| `FREE_REWARD_VERIFICATION_REQUIRED`（Loomy） | 触发风控 | 需在 Loomy 主窗口手动点一次「每日积分签到」完成安全验证 |
| `没有 dailyCheckIn`（Loomy） | 当前是团队账号 | 在 Loomy 里切回个人账号 |
| `查询签到状态失败: HTTP 5xx` | 服务端临时故障 | 稍后重跑 |
| `网络错误`（exit 2） | 本机网络/代理问题 | 检查网络与代理设置后重跑 |
| MiniMax Code 报 `取不到请求签名常量` | 客户端没装或换过安装目录 | 打开一次 MiniMax Code 桌面端；或设置 `MCODE_SIGN_SECRET` |

## 登录状态更新

登录状态过期是唯一常见的失败原因，处理方式都是一样的：**在对应客户端重新登录一次**，
然后重跑。脚本下次会自动读到新的状态，不需要改任何文件、不需要重装。

实在想重来：删掉脚本目录里对应的 `*_token.json` 再跑。

## 安全提醒

- 日志里不会出现 token / cookie 明文；
- `*_token.json` 等于你本机客户端里的登录态，**不要**提交到仓库或分享给别人；
  仓库的 `.gitignore` 已经把它们排除；
- 各产品脚本只与对应厂商的官方域名通信，不会把登录状态发往第三方地址。