# 把 droplet 上手机账号库的最新备份拉到本机（异地备份），注册 / 删除每天一次的 Windows 定时任务。
#
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Server root@<droplet>          # 每天 12:00
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Server root@<droplet> -RunNow  # 先拉一次试试
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Unregister
#
# droplet 那边由 deploy/mobile-db-backup.sh 每天生成 /var/backups/sec-downloader-mobile/latest.db。
# 这里用 scp（要本机 ssh 免密能登上去）拉到 $Dest\mobile-YYYYMMDD.db，留最近 $Keep 天的
# （隐私政策写着删号后的备份 30 天左右清掉）；很久没拉成时也至少留最新 3 份，免得一份都不剩。
# StartWhenAvailable：到点时电脑没开，下次开机补拉一次。输出追加到 $Dest\pull.log。
param(
    [string]$Server,
    [string]$Remote = "/var/backups/sec-downloader-mobile/latest.db",
    [string]$Dest = (Join-Path $env:USERPROFILE "Backups\sec-downloader-mobile"),
    [int]$Keep = 30,        # 天
    [string]$At = "12:00",
    [switch]$RunNow,
    [switch]$Pull,          # 定时任务调用时带这个：只拉一次，不注册
    [switch]$Unregister
)
$ErrorActionPreference = "Stop"
$Name = "sec-downloader mobile db backup pull"

if ($Unregister) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Output "已删除定时任务：$Name"
    }
    return
}
if (-not $Server) { throw "要给 -Server，比如 root@<droplet 地址>" }

function Invoke-Pull {
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    $log = Join-Path $Dest "pull.log"
    $target = Join-Path $Dest ("mobile-{0}.db" -f (Get-Date -Format yyyyMMdd))
    $tmp = "$target.tmp"
    Add-Content $log "==== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
    & scp -q -o BatchMode=yes -o ConnectTimeout=20 "${Server}:$Remote" $tmp 2>&1 | Add-Content $log
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $tmp) -or (Get-Item $tmp).Length -eq 0) {
        Remove-Item $tmp -ErrorAction SilentlyContinue
        Add-Content $log "拉取失败（scp 退出码 $LASTEXITCODE）"
        throw "拉取失败，见 $log"
    }
    Move-Item -Force $tmp $target
    Add-Content $log "已存 $target（$((Get-Item $target).Length) 字节）"
    $oldest = "mobile-{0}.db" -f (Get-Date).AddDays(-$Keep).ToString("yyyyMMdd")
    Get-ChildItem $Dest -Filter "mobile-*.db" | Sort-Object Name -Descending | Select-Object -Skip 3 |
        Where-Object { $_.Name -lt $oldest } | ForEach-Object { Remove-Item $_.FullName; Add-Content $log "删旧 $($_.Name)" }
    Write-Output "已存 $target"
}

if ($Pull) { Invoke-Pull; return }

$taskArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Pull -Server `"$Server`" " +
        "-Remote `"$Remote`" -Dest `"$Dest`" -Keep $Keep"
$action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless powershell.exe $taskArgs"
$trigger = New-ScheduledTaskTrigger -Daily -At $At
# 和 pe_rank_daily.ps1 一样：用电池时也跑，不然笔记本不插电那天就漏拉
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "已注册定时任务：$Name（每天 $At，存到 $Dest，留 $Keep 天）"
if ($RunNow) { Invoke-Pull }
