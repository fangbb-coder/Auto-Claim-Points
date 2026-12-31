# Auto-Claim-Points · 7 款 AI 工具每日签到

一条命令跑完 **MiniMax Code、TRAE CN、WorkBuddy、Qoder CN、WPS Comate、WPS 灵犀、
Loomy（讯飞）** 的每日签到领积分。

- **接口直连**：直接调用各产品自己的每日签到接口，不做浏览器自动化。
- **零手工**：每个产品的登录状态都从本机已安装的客户端里自动取得，
  使用者不需要手工复制任何 token / cookie。
- **幂等**：当天已领过时接口返回「已领」，重复跑不会多领积分。
- **纯标准库**：Python 3.10+ 直接跑，核心脚本不依赖第三方包
  （只有 MiniMax Code 的 UI 回退路径需要 playwright，可不装）。

## 快速开始

```bash
git clone https://github.com/fangbb-coder/Auto-Claim-Points.git
cd Auto-Claim-Points

python scripts/checkin.py --list        # 看支持哪些产品
python scripts/checkin.py --dry-run     # 只查状态，不领取
python scripts/checkin.py               # 全部领取
python scripts/checkin.py --only loomy  # 只跑一个
```

退出码：**0** 全部成功/已领 · **1** 有产品失败 · **2** 仅网络类失败。

## 每日积分一览

| 产品 | 站点 | 每日积分 |
|---|---|---|
| MiniMax Code | agent.minimaxi.com | 400（第 4/7 天 1000） |
| TRAE CN | api.trae.cn | 100 |
| WorkBuddy | www.workbuddy.cn | 100（连签有额外） |
| Qoder CN | openapi.qoder.com.cn 权益中心 | 100 Credits |
| WPS Comate | plus.wps.cn（活动 606 / 任务 1009） | 100 智点 |
| WPS 灵犀 | lingxi.wps.cn | 100 智点（连签 7 天一轮） |
| Loomy | loomy.xunfei.cn | 2000 积分 |

## 目录结构

```
scripts/
  checkin.py                 统一入口：调度 7 个产品、汇总结果
  minimax_code_checkin.py    MiniMax Code
  mcode_api.py               MiniMax Code 的接口层
  trae_checkin.py            TRAE CN
  workbuddy_checkin.py       WorkBuddy
  qoder_checkin.py           Qoder CN
  comate_checkin.py          WPS Comate
  lingxi_checkin.py          WPS 灵犀
  loomy_checkin.py           Loomy
references/                  接口、会话来源、排查与定时说明
templates/                   Agent 定时 prompt、Windows 计划任务安装脚本
SKILL.md                     技能元数据（可打包成 WorkBuddy / Claude 等平台的技能）
```

## 本机会话从哪来

每个产品的登录状态都来自**该客户端自己保存在本机上的数据**：

| 产品 | 会话来源 |
|---|---|
| MiniMax Code | 桌面端登录数据；请求签名常量从本机客户端资源里读取（可用 `MCODE_SIGN_SECRET` 覆盖） |
| TRAE CN | 客户端当前会话（未运行时脚本会启动一次再取） |
| WorkBuddy | 客户端当前会话 + 本地加密的登录信息 |
| Qoder CN | 桌面端登录数据 |
| WPS Comate / WPS 灵犀 | 桌面端本地数据里的登录 cookie（同一账号） |
| Loomy | 桌面端本地数据里的登录 cookie |

细节见 `references/credentials.md`。

## 定时执行

```powershell
# Windows 计划任务（安装脚本见 templates/install_windows_task.ps1）
powershell -ExecutionPolicy Bypass -File templates\install_windows_task.ps1
```

Agent 内置定时任务：用 `templates/agent_cron_prompt.txt`。
详见 `references/scheduling.md`。

## 合规提醒

- 脚本只与各产品官方域名通信，登录状态不会发往任何第三方地址；
- 请在自己的账号上使用，遵守各厂商的服务条款；
- 仓库里不含任何真实凭据：token / cookie / 日志都在 `.gitignore` 里。

## License

MIT
