# 接口速查（api-endpoints）

> 下面列出的是各产品**自己的每日签到接口**。请求全部为 HTTPS，且只发往下列固定域名。

## 1. MiniMax Code —— agent.minimaxi.com

鉴权：`Authorization: Bearer <accessToken>`，另需两个随请求计算的签名头
（`x-timestamp`、`x-signature`、`yy`）。

```
GET  /minimax-cloud/api/v1/signin/status   → 签到面板：days[] 里 is_today 那天的 status
                                              status=3 表示今天已签到，status=2 可领取
POST /minimax-cloud/api/v1/signin/claim    → 领取（当天已领时服务端返回已领取状态）
```

请求签名密钥不写死在代码里：脚本优先读环境变量 `MCODE_SIGN_SECRET`，否则从本机
已安装的 MiniMax Code 客户端资源里读取。

## 2. TRAE CN —— api.trae.cn

鉴权：`Authorization: Cloud-IDE-JWT <token>` + 必需头 `x-device-id`。

```
POST /trae/api/v2/ug/checkin_credits/status   → checked_in / credits / extra_credits
POST /trae/api/v2/ug/checkin_credits/claim    → 领取（code=0 成功，重复领取同样返回成功）
```

要点：`x-device-id` 必须是该客户端在服务端注册过的**十进制设备号**；用错值时服务端
会返回 **9074「当前参与用户太多」**，这条文案与真实原因无关。

## 3. WorkBuddy —— www.workbuddy.cn

鉴权：`Authorization: Bearer <accessToken>` + 必需头 `X-User-Id`。

```
POST /v2/billing/meter/checkin-activity-status → today_checked_in / streak_days /
                                                  today_credit / total_credits
POST /v2/billing/meter/daily-checkin            → 领取
```

## 4. Qoder CN —— openapi.qoder.com.cn（权益中心）

鉴权：`Authorization: Bearer <token>`。

```
GET  /sash/api/v1/me/campaigns                        → 活动列表
POST /sash/api/v1/me/campaigns/{campaignId}/claim     → 领取
```

要点：每日活动的 `campaignId` **每天都会变**，必须按特征动态挑选
（`actionType=CLAIM_BENEFIT`、`benefit.kind=CREDITS`、`benefit.amount=100`、
标题含「每天领」/ Daily，且在当前时间窗内）。同一活动重复领取是幂等的。

## 5. WPS Comate —— plus.wps.cn

活动 606 / 任务 1009「Comate每日签到领100额度」，每日 0 点（UTC+8）重置。

```
GET  /ops/activity/api/v1/activities/606/missions/{id}           → status=received 表示今天已领
POST /ops/activity/api/v1/activities/606/missions/{id}/conditions → 条件上报
POST /ops/activity/api/v1/activities/606/missions/{id}/awards     → 领取
```

当天已领过时 awards 返回 400 `code=40010002「请勿重复领取」`，按已签到处理。
鉴权只用 cookie `wps_sid`。

## 6. WPS 灵犀 —— lingxi.wps.cn

任务中心「每日登录奖励」100 智点，连签 7 天一轮（第 7 天 200），智点 31 天有效。

```
GET  /api/public/v1/growth_plan?include=login_reward&entry_scope=lingxi_client
     → data.login_reward[] 里 task_key == "daily_check_in"
       status(claimed/claimable) / reward_amount / period_key(YYYYMMDD) / claimed_at
POST /api/public/v1/tasks/daily_check_in/claim   → 领取（幂等）
```

判定「今天已领」要同时看 `status` 与 `period_key`：服务端会保留上一期记录，
`period_key` 不等于今天就说明今天还没领。鉴权同样只用 cookie `wps_sid`。

## 7. Loomy —— loomy.xunfei.cn（讯飞）

Workspace Base：`https://loomy.xunfei.cn/api/workspace/`

```
GET  /auth/points-summary
     → {"success":true,"data":{"permanent":…,"daily":…,
        "dailyCheckIn":{"status":"available|claimed","amount":2000,
                        "businessDate":"2026-01-01","resetsAt":"…"}}}
POST /points/daily-check-in   body {"businessDate":"<摘要返回的 businessDate>"}
     → 200 {"success":true,"data":{"dailyCheckIn":{"status":"claimed",…}}}
```

要点：
- 鉴权只用 cookie `loomy_web_session`；请求带 `X-Loomy-Client: loomy-desktop/<版本>`。
- 同一天重复提交仍返回 200 + claimed（幂等）。
- `businessDate` **必须用接口返回值**，不要用本机日期；日期不对会返回
  409 `DAILY_CHECK_IN_DATE_CHANGED`（重跑即可拿到新日期）。
- 触发风控时返回 409 `FREE_REWARD_VERIFICATION_REQUIRED`，需要在桌面端主窗口手动完成一次安全验证。
- 未登录返回 401 `UNAUTHENTICATED`。

## 通用响应约定

| 产品 | 成功判据 | 登录态失效 | 已领过 |
|---|---|---|---|
| MiniMax Code | HTTP 200 + 面板当天 status=3 | 401 / 无效 token | status=3 |
| TRAE CN | code=0 | 401 | checked_in=true |
| WorkBuddy | code=0 | 401/403 | today_checked_in=true |
| Qoder CN | HTTP 200 | 401/403 | claimStatus=CLAIMED |
| WPS Comate | 2xx | 401 | 400 code=40010002 |
| WPS 灵犀 | result=ok | 401/403 | status=claimed |
| Loomy | success=true + dailyCheckIn.status=claimed | 401 | 200 + claimed |