<#
.SYNOPSIS
  安装 / 卸载 Windows 计划任务：每天定时跑 scripts\checkin.py。

.DESCRIPTION
  在当前用户下注册一个每天定时的计划任务（默认 09:00），执行本仓库的
  scripts\checkin.py；错过的执行会在下次开机后补跑（StartWhenAvailable）。

  说明：
    * 脚本要读到各客户端的登录状态，所以任务必须在你的登录账号上下文里跑
      （LogonType Interactive），不能是 SYSTEM。
    * 不写注册表自启动项；需要「登录即跑」请用 -WithLogonSwitch。

.EXAMPLE
  pwsh -File templates\install_windows_task.ps1
  pwsh -File templates\install_windows_task.ps1 -Uninstall
#>
param(
    [switch]$Uninstall,
    [switch]$WithLogonSwitch,
    [string]$Time = '09:00',
    [string]$TaskName = 'AI-Daily-Checkin',
    [string]$RunKeyName = 'AI-Daily-Checkin',
    [string]$Python = ''
)

$ErrorActionPreference = 'Stop'
$TemplatesDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $TemplatesDir
$Runner = Join-Path $Root 'scripts\checkin.py'
$RunKeyPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

function Get-RealPythonW {
    param([string]$Candidate)
    # venv 里的 pythonw.exe 是跳板：它会再拉起 base 解释器，而且拉的是**控制台版** python.exe。
    # 由任务计划程序拉起时，那个控制台进程会卡在首次 print 的输出上。
    # 所以这里顺着 pyvenv.cfg 找到真正的无窗口 base 解释器。
    if (-not $Candidate) { return $null }
    $scriptsDir = Split-Path -Parent $Candidate
    $venvRoot = Split-Path -Parent $scriptsDir
    $cfg = Join-Path $venvRoot 'pyvenv.cfg'
    if (Test-Path $cfg) {
        $m = Select-String -Path $cfg -Pattern '^\s*home\s*=\s*(.+?)\s*$' | Select-Object -First 1
        if ($m) {
            $home = $m.Matches[0].Groups[1].Value.Trim()
            $real = Join-Path $home 'pythonw.exe'
            if (Test-Path $real) { return $real }
        }
    }
    return $Candidate
}

function Find-PythonW {
    $cands = New-Object System.Collections.Generic.List[string]
    if ($Python) { $cands.Add($Python) }
    # 1) uv 管理的真实解释器（版本高的优先）
    $uvRoot = Join-Path $env:APPDATA 'uv\python'
    if (Test-Path $uvRoot) {
        Get-ChildItem $uvRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^cpython-3\.\d+\.\d+' } |
        Sort-Object { [version](($_.Name -replace '^cpython-', '') -replace '-windows.*$', '') } -Descending |
        ForEach-Object { $cands.Add((Join-Path $_.FullName 'pythonw.exe')) }
    }
    # 2) 常规安装
    $progRoot = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path $progRoot) {
        Get-ChildItem $progRoot -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending |
        ForEach-Object { $cands.Add((Join-Path $_.FullName 'pythonw.exe')) }
    }
    # 3) PATH
    $onPath = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
    if ($onPath) { $cands.Add($onPath) }
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c)) { return (Get-RealPythonW $c) }
    }
    return $null
}

if ($Uninstall) {
    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        Write-Host "[ok] 已删除计划任务 $TaskName"
    } catch { Write-Host "[skip] 计划任务 $TaskName 不存在或无权删除: $($_.Exception.Message)" }
    try {
        Remove-ItemProperty -Path $RunKeyPath -Name $RunKeyName -ErrorAction Stop
        Write-Host "[ok] 已删除注册表启动项 $RunKeyName"
    } catch { Write-Host "[skip] 注册表启动项 $RunKeyName 不存在: $($_.Exception.Message)" }
    exit 0
}

if (-not (Test-Path $Runner)) { Write-Error "找不到 runner: $Runner" }
$PythonW = Find-PythonW
if (-not $PythonW) { Write-Error '找不到 pythonw.exe，请用 -Python 指定完整路径' }
Write-Host "[info] pythonw : $PythonW"
Write-Host "[info] runner  : $Runner"

# ---- 计划任务（每天定时 + 错过的补跑） ----
$action = New-ScheduledTaskAction -Execute $PythonW -Argument ('"{0}"' -f $Runner) -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "[ok] 计划任务已注册: $TaskName  (每天 $Time，错过的开机后补跑)"

# ---- 可选：登录即跑（HKCU Run） ----
if ($WithLogonSwitch) {
    $runValue = '"{0}" "{1}"' -f $PythonW, $Runner
    New-ItemProperty -Path $RunKeyPath -Name $RunKeyName -Value $runValue -PropertyType String -Force | Out-Null
    Write-Host "[ok] 登录启动项已写入: HKCU Run -> $RunKeyName"
    Write-Host "       $runValue"
}

Write-Host "[ok] 完成。手动跑一次验证：python `"$Runner`""