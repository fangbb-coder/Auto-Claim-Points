# 定时执行（scheduling）

## 方式 A：手动运行

```bash
python scripts/checkin.py
```

## 方式 B：Windows 计划任务

仓库自带安装脚本：

```powershell
powershell -ExecutionPolicy Bypass -File templates\install_windows_task.ps1
```

它会创建一个每天 09:00 执行 `python scripts\checkin.py` 的计划任务，并把
工作目录设成仓库根目录。卸载：

```powershell
Unregister-ScheduledTask -TaskName "AI-Daily-Checkin" -Confirm:$false
```

> 计划任务用的是你自己的账号上下文，脚本才能读到各客户端的登录状态。
> 如果机器处于锁屏/休眠状态，个别客户端的会话可能取不到，这时手动跑一次即可。

## 方式 C：Agent 内置定时任务

把 `templates/agent_cron_prompt.txt` 的内容填进任意 Agent 的定时任务（例如每天 09:05，
cron 表达式 `5 9 * * *`），并把其中的 `<SKILL_DIR>` 换成仓库实际所在目录。

prompt 里写清三件事：

1. 干什么：跑 `python scripts/checkin.py`；
2. 何时算完成：拿到每个产品的 exit 码；
3. 何时汇报：**全部 exit 0 就静默**，有失败才汇报失败的产品、原因与日志位置。

## 方式 D：其它系统

macOS launchd / Linux systemd timer 都可以，命令就是
`python /path/to/Auto-Claim-Points/scripts/checkin.py`。

## 建议的执行时间

每天 **09:00 前后**最稳：部分产品的当日任务在早上才开放，过早执行会提示任务未开放。

## 不会重复领取

- 接口层：当天已领时，各家返回的都是"已领"状态（200 + claimed / replayed=true /
  `code=40010002` 等），重复调用不会多发积分；
- 因此多个触发源（手动 + 定时）可以在同一天各跑一次，互不影响，也不需要额外的状态文件。