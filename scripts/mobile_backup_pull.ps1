# 把 droplet 上手机账号库的最新备份拉到本机（异地备份），注册 / 删除每天一次的 Windows 定时任务。
#
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Server root@<droplet>          # 每天 12:00
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Server root@<droplet> -RunNow  # 先拉一次试试
#   powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Unregister
#
# droplet 那边由 deploy/mobile-db-backup.sh 每天生成 /var/backups/sec-downloader-mobile/latest.db。
# 这里用 scp（要本机 ssh 免密能登上去）拉到 $Dest\mobile-YYYYMMDD.db，日期是**那份备份做成的日期**，
# 不是拉的日期；那边停了备份（latest.db 超过 2 天没更新）就算失败，不存、不删旧的。留最近 $Keep 天的
# （隐私政策写着删号后的备份 30 天左右清掉）；很久没拉成时也至少留最新 3 份，免得一份都不剩。
# StartWhenAvailable：到点时电脑没开，下次开机补拉一次。输出追加到 $Dest\pull.log。
# 失败时弹一条 Windows 通知。电脑一直没开、任务没起来这类弹不出来的，靠心跳：把心跳服务的地址放进用户环境变量
# SEC_BACKUP_PULL_HEARTBEAT_URL，拉成功了访问一次，没收到由那边发邮件（见 app/core/heartbeat.py）。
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

$MaxAgeDays = 2

function Write-Log([string]$Text) {
    Add-Content -Path (Join-Path $Dest "pull.log") -Value $Text -Encoding UTF8
}

function Show-Failure([string]$Text) {
    # 通知弹不出来（没有桌面会话之类）不能盖掉真正的错误
    try {
        [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime]
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $body = [Security.SecurityElement]::Escape($Text)
        $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>手机账号库的备份没拉成</text><text>$body</text></binding></visual></toast>")
        $app = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
            (New-Object Windows.UI.Notifications.ToastNotification $xml))
    } catch { Write-Log "通知没弹出来：$_" }
}

function Get-Backup {
    $tmp = Join-Path $Dest "incoming.tmp"
    Remove-Item $tmp -ErrorAction SilentlyContinue
    # scp 只要往错误输出写一行，Stop 模式就会当场中断，原因来不及记进日志
    $ErrorActionPreference = "Continue"
    # -p 保留修改时间：靠它知道这份备份是哪天做的
    & scp -p -q -o BatchMode=yes -o ConnectTimeout=20 "${Server}:$Remote" $tmp 2>&1 | ForEach-Object { Write-Log "scp: $_" }
    $code = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($code -ne 0 -or -not (Test-Path $tmp)) { throw "scp 没成功（退出码 $code）" }

    $made = (Get-Item $tmp).LastWriteTime
    if ($made -lt (Get-Date).AddDays(-$MaxAgeDays)) {
        throw "服务器上最新的备份是 $($made.ToString('yyyy-MM-dd')) 的：那边的每日备份停了"
    }
    $head = New-Object byte[] 15
    $f = [IO.File]::OpenRead($tmp)
    try { $n = $f.Read($head, 0, 15) } finally { $f.Close() }
    if ($n -lt 15 -or [Text.Encoding]::ASCII.GetString($head) -ne "SQLite format 3") { throw "拉回来的不是数据库文件" }

    $target = Join-Path $Dest ("mobile-{0}.db" -f $made.ToString("yyyyMMdd"))
    Move-Item -Force $tmp $target
    Write-Log "已存 $target（$((Get-Item $target).Length) 字节）"
    $oldest = "mobile-{0}.db" -f (Get-Date).AddDays(-$Keep).ToString("yyyyMMdd")
    Get-ChildItem $Dest -Filter "mobile-*.db" | Sort-Object Name -Descending | Select-Object -Skip 3 |
        Where-Object { $_.Name -lt $oldest } | ForEach-Object { Remove-Item $_.FullName; Write-Log "删旧 $($_.Name)" }
    return $target
}

function Invoke-Pull {
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    Write-Log "==== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
    try {
        $target = Get-Backup
    } catch {
        Remove-Item (Join-Path $Dest "incoming.tmp") -ErrorAction SilentlyContinue
        Write-Log "失败：$_"
        Show-Failure "$_"
        throw
    }
    Write-Output "已存 $target"
    if ($env:SEC_BACKUP_PULL_HEARTBEAT_URL) {
        try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 $env:SEC_BACKUP_PULL_HEARTBEAT_URL | Out-Null }
        catch { Write-Log "心跳没报上去" }
    }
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
