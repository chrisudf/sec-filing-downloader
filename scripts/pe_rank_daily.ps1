# 注册 / 删除 watchlist PE 分位表的每日盘后定时任务（Windows 任务计划程序，当前用户）。
#
#   powershell -ExecutionPolicy Bypass -File scripts\pe_rank_daily.ps1              # 周二到周六 08:00
#   powershell -ExecutionPolicy Bypass -File scripts\pe_rank_daily.ps1 -At 09:30
#   powershell -ExecutionPolicy Bypass -File scripts\pe_rank_daily.ps1 -Unregister
#
# 为什么天天跑：EPS 一季度才变，但股价天天变，当前 PE 和它的分位也跟着天天变；一周跌 10%
# 的行情里按周刷新，分位最多落后 5 个交易日。下财年修正（30 天）也是按天滚的。
# 时点按本机时区。布里斯班无夏令时：周二到周六 08:00 = 美东周一到周五 18:00（EDT）/ 17:00（EST），
# 两季都在收盘后——盘中跑 yfinance 末根是未收盘 K 线。美股休市日照跑，收盘还是上一交易日的，无害。
# conhost --headless：不弹黑窗口挂 5 分钟；StartWhenAvailable：到点时电脑没开/没登录，
# 下次可用时补跑（只补一次，不逐天补）。输出追加到 reports\pe_rank\scheduled.log，结果照常写 reports\pe_rank\。
# 以前的每周任务（"sec-downloader pe_rank weekly"）注册时会顺手删掉，免得周六跑两次。
param(
    [string]$At = "08:00",
    [ValidateSet("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
    [string[]]$Days = @("Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"),
    [switch]$Unregister
)
$ErrorActionPreference = "Stop"
$Name = "sec-downloader pe_rank daily"
$OldName = "sec-downloader pe_rank weekly"

foreach ($n in @($OldName) + @(if ($Unregister) { $Name })) {
    if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $n -Confirm:$false
        Write-Output "已删除定时任务：$n"
    }
}
if ($Unregister) { return }

$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Log = Join-Path $Root "reports\pe_rank\scheduled.log"
if (-not (Test-Path $Py)) { throw "找不到 venv 的 python：$Py" }
New-Item -ItemType Directory -Force -Path (Split-Path $Log) | Out-Null

# 每次运行先写一行时间戳，出问题时 log 里能对上是哪一天
$inner = "echo ==== %DATE% %TIME% ==== >> `"$Log`" && `"$Py`" valuation\pe_rank.py >> `"$Log`" 2>&1"
$action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless cmd.exe /c `"$inner`"" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Days -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings `
    -Description "美股每个交易日收盘后跑 valuation/pe_rank.py：watchlist 当前 PE 的历史分位 + 前瞻 PE（sec-filing-downloader）" `
    -Force | Out-Null

$t = Get-ScheduledTask -TaskName $Name
Write-Output ("已注册：{0}，美股每个交易日盘后跑（本机时区 {1} 的 {2}），下次运行 {3}" -f $Name, ($Days -join "/"), $At,
    (Get-ScheduledTaskInfo -TaskName $Name).NextRunTime)
