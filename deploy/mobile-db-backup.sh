#!/bin/sh
# 手机账号库（jobs 卷里的 mobile/mobile.db）每天备份一份到宿主机，留 KEEP_DAYS 天。
#
# droplet 上 root 的 crontab（每天 03:30，按宿主机时区）：
#   30 3 * * * sh /opt/sec-filing-downloader/deploy/mobile-db-backup.sh >> /root/logs/sec-mobile-backup.log 2>&1
#
# 在容器里用 SQLite 的在线备份（服务照跑，拿到一致的快照，并做 integrity_check），再 docker cp
# 出来。库里只有密码的 scrypt 摘要和 token 的 SHA-256，没有明文；备份文件和目录仍只给 root 读。
# 只放在 droplet 本机挡不住整台机器出事，异地那份由本机拉取（scripts/mobile_backup_pull.ps1）。
set -eu

DEST=${MOBILE_BACKUP_DIR:-/var/backups/sec-downloader-mobile}
KEEP_DAYS=${MOBILE_BACKUP_KEEP_DAYS:-14}
COMPOSE_DIR=$(cd "$(dirname "$0")" && pwd)
STAMP=$(date +%Y%m%d)
NAME="mobile-$STAMP.db"
IN_CONTAINER="/app/jobs/backup-tmp/$NAME"

umask 077
mkdir -p "$DEST"
chmod 700 "$DEST"

cd "$COMPOSE_DIR"
echo "==== $(date '+%F %T')"
# 限时：万一卡住（锁之类），别让每天的 cron 越积越多
timeout 300 docker compose exec -T sec-downloader python -m app.mobile.store backup "$IN_CONTAINER"
docker compose cp "sec-downloader:$IN_CONTAINER" "$DEST/$NAME.tmp"
docker compose exec -T sec-downloader rm -f "$IN_CONTAINER"
chmod 600 "$DEST/$NAME.tmp"
mv "$DEST/$NAME.tmp" "$DEST/$NAME"
ln -sfn "$NAME" "$DEST/latest.db"

# 只删本脚本生成的、过了保留期的文件
find "$DEST" -maxdepth 1 -type f -name 'mobile-*.db' -mtime +"$KEEP_DAYS" -print -delete
ls -l "$DEST/$NAME"
# 走到这里才算成功：报一次平安（地址在 .env 的 MOBILE_BACKUP_HEARTBEAT_URL，没配就什么都不做）
docker compose exec -T sec-downloader python -m app.core.heartbeat MOBILE_BACKUP_HEARTBEAT_URL
