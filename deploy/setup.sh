#!/usr/bin/env bash
# 在 Ubuntu 24.04 服务器上安装或更新网站，可以重复运行。
#   sudo bash deploy/setup.sh 你的域名 [第一次安装时要导入的数据库备份.db.gz]
set -euo pipefail

DOMAIN="${1:-}"
FIRST_DB="${2:-}"
APP=/opt/stardew-qa
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

fail() { echo "没有完成：$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || fail "请在命令前面加 sudo。"
[[ "$DOMAIN" =~ ^([a-z0-9-]+\.)+[a-z]{2,}$ ]] || fail "请写上域名，用小写，例如 sudo bash deploy/setup.sh example.com"
[[ "$SRC" != "$APP" ]] || fail "请从上传的新文件夹里运行，不要在 $APP 里运行。"
[[ -z "$FIRST_DB" || -f "$FIRST_DB" ]] || fail "找不到数据库备份 $FIRST_DB"

as_site() { (cd "$APP" && runuser -u stardew -- env PYTHONDONTWRITEBYTECODE=1 "$@"); }

echo "== 安装系统软件"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq python3-venv caddy rsync curl
timedatectl set-timezone Asia/Shanghai

id stardew >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin stardew
install -d -m 755 "$APP"
install -d -m 750 -o stardew -g stardew "$APP/data" "$APP/backups"

if [[ -f "$APP/data/app.db" && -x "$APP/.venv/bin/python" ]]; then
	echo "== 更新前先备份数据库"
	as_site .venv/bin/python scripts/backup_db.py --local || fail "备份没有成功，先不更新。看上面的原因。"
fi

echo "== 放置网站文件"
# data、backups、.env 是服务器自己的，更新时不碰。
rsync -a --delete --chown=root:root --chmod=D755,F644 \
	--exclude=/.env --exclude=/.venv --exclude=/.git --exclude=/data --exclude=/backups \
	"$SRC/" "$APP/"
for name in core_titles.txt wiki_groups.json; do
	install -m 644 -o stardew -g stardew "$SRC/data/$name" "$APP/data/$name"
done
# 敏感词表可能在服务器上改过，只在第一次放进去。
[[ -f "$APP/data/sensitive_words.txt" ]] ||
	install -m 644 -o stardew -g stardew "$SRC/data/sensitive_words.txt" "$APP/data/sensitive_words.txt"

echo "== 安装 Python 依赖"
[[ -x "$APP/.venv/bin/python" ]] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/python" -m pip install -q --disable-pip-version-check \
	-i https://mirrors.aliyun.com/pypi/simple/ -r "$APP/requirements-server.txt"

if [[ ! -f "$APP/.env" ]]; then
	secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
	sed -e "s|^SESSION_SECRET=.*|SESSION_SECRET=$secret|" \
		-e "s|^SITE_HTTPS=.*|SITE_HTTPS=1|" \
		-e "s|^CHAT_PROVIDER=.*|CHAT_PROVIDER=cloud|" "$APP/.env.example" >"$APP/.env"
fi
chown root:stardew "$APP/.env"
chmod 640 "$APP/.env"

if [[ -n "$FIRST_DB" ]]; then
	[[ ! -f "$APP/data/app.db" ]] || fail "服务器上已经有数据库了，不会覆盖。要恢复备份请看 deploy/README.md。"
	echo "== 导入数据库"
	copy="$APP/backups/$(basename "$FIRST_DB")"
	install -m 600 -o stardew -g stardew "$FIRST_DB" "$copy"
	as_site .venv/bin/python scripts/restore_db.py "$copy"
fi

echo "== 设置开机自启和每日备份"
install -m 644 "$APP"/deploy/stardew-qa.service "$APP"/deploy/stardew-backup.service \
	"$APP"/deploy/stardew-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q stardew-qa.service
systemctl restart stardew-qa.service
systemctl enable -q --now stardew-backup.timer

echo "== 设置 HTTPS"
install -d -m 755 -o caddy -g caddy /var/log/caddy
new="$(mktemp)"
sed "s|^SITE_DOMAIN |$DOMAIN |" "$APP/deploy/Caddyfile" >"$new"
chmod 644 "$new"
# 用 caddy 账号检查，免得日志文件变成 root 的，Caddy 自己写不进去。
runuser -u caddy -- env HOME=/var/lib/caddy caddy validate --adapter caddyfile --config "$new" >/dev/null 2>&1 ||
	fail "HTTPS 配置没有通过检查：runuser -u caddy -- env HOME=/var/lib/caddy caddy validate --adapter caddyfile --config $new"
if [[ -f /etc/caddy/Caddyfile ]] && ! cmp -s "$new" /etc/caddy/Caddyfile; then
	cp -p /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak-$(date +%Y%m%d-%H%M%S)"
fi
install -m 644 "$new" /etc/caddy/Caddyfile
rm -f "$new"
systemctl enable -q caddy
systemctl reload-or-restart caddy

echo "== 检查网站"
for _ in $(seq 60); do
	if curl -fs -o /dev/null -m 3 http://127.0.0.1:8000/privacy; then
		echo "网站已经在运行。域名解析好、安全组放行 80 和 443 之后，打开 https://$DOMAIN"
		grep -q '^CLOUD_API_KEY=.' "$APP/.env" ||
			echo "还没填千问的密钥：sudo nano $APP/.env，填好后 sudo systemctl restart stardew-qa"
		exit 0
	fi
	sleep 1
done
journalctl -u stardew-qa -n 30 --no-pager >&2
fail "网站没有启动，原因在上面的日志里。"
