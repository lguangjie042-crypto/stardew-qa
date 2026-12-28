# 部署到服务器

这些步骤按 Ubuntu 24.04 写，用 `setup.sh` 一次装好网站、HTTPS、开机自启和每日备份。

## 1. 租服务器之前先确认

- **配置**：2 核 2G 就够，系统选 **Ubuntu 24.04**。不需要显卡。
- **备案**：中国内地的服务器，域名必须先备案才能打开。个人备案的网站名称不能涉及论坛、社区这类内容，本站有论坛和私信，所以**付款前先问服务商的备案客服**：「我的网站有论坛、私信和 AI 问答，用个人名义能备案吗？还要办什么？」
- **AI 功能**：面向公众提供 AI 问答，可能要向省级网信办登记，并在网站上写明所用模型的名称和备案号。同样先问清楚。
- 香港和海外的服务器不用备案，但内地访问会慢一些，也不等于不用遵守内地的规定。

## 2. 准备

1. 把域名解析（A 记录）到服务器的公网 IP。
2. 在服务器的安全组里放行 **80、443 和 22** 端口。8000 和 11434 不要放行。

## 3. 从电脑上传

在电脑的 PowerShell 里运行，把 `服务器IP` 换成你的。登录名阿里云一般是 `root`。

打包网站代码（只包含已经提交到 Git 的内容，不会带上 `.env`）：

```powershell
cd $env:USERPROFILE\stardew-qa
```

```powershell
git archive -o site.tar.gz HEAD
```

备份一份数据库，里面有 Wiki 资料和现有账号。命令会显示备份文件的名字：

```powershell
.\.venv\Scripts\python.exe scripts\backup_db.py --local
```

上传，把文件名换成刚才显示的：

```powershell
scp site.tar.gz backups\stardew-日期-时间.db.gz root@服务器IP:/root/
```

## 4. 在服务器上安装

先用 `ssh root@服务器IP` 登录，再逐条运行：

```bash
rm -rf /root/site && mkdir /root/site && tar xf /root/site.tar.gz -C /root/site
sudo bash /root/site/deploy/setup.sh 你的域名 /root/stardew-日期-时间.db.gz
```

`setup.sh` 会自动生成新的 `SESSION_SECRET`。然后填设置：

```bash
sudo nano /opt/stardew-qa/.env
```

| 设置 | 填什么 |
|---|---|
| `CLOUD_API_KEY`、`CLOUD_BASE_URL` | 阿里云百炼的密钥和地址，和电脑上的一样 |
| `ASK_AI_PER_PERSON`、`ASK_DAILY_LIMIT` | 每人每天、全站每天最多用 AI 回答几次，默认 3 和 500。想少花钱就调小 |
| `SITE_CONTACT` | 隐私说明里公开显示的联系方式，别用私人邮箱 |
| `SITE_ICP` | 备案号，备案下来后再填 |
| `SITE_DONATE_URL` | 爱发电主页网址，填了页脚才有「为爱发电」链接 |
| `SMTP_*` | 发邮件的设置，填了才能用邮箱找回密码 |
| `BACKUP_OSS_*` | 异地备份，见第 5 步 |

保存后重启，设置才会生效：

```bash
sudo systemctl restart stardew-qa
```

打开 `https://你的域名`。如果还没有管理员，先注册一个账号，再运行：

```bash
cd /opt/stardew-qa && sudo -u stardew .venv/bin/python scripts/make_admin.py 用户名
```

## 5. 异地备份

每天 4:10 自动备份到服务器的 `/opt/stardew-qa/backups`，留 14 份。服务器坏了这些也会没，所以要再传一份到阿里云 OSS：

1. 在 OSS 控制台新建 Bucket：权限选**私有**，地域选和服务器**不同**的。备份里有邮箱和私信，不能公开。
2. 在 Bucket 的「生命周期」里设置 `stardew-qa/` 下的文件 30 天后删除。
3. 在 RAM 控制台新建一个用户，只给它这个 Bucket 的 `oss:PutObject` 权限。这样服务器被入侵也删不掉备份。
4. 把它的 AccessKey 和 Bucket 信息填进 `.env` 的 `BACKUP_OSS_*`。

马上试一次：

```bash
sudo systemctl start stardew-backup; sudo journalctl -u stardew-backup -n 5 --no-pager
```

看到「本机和 OSS 都有」就成功了。以后在网站的「管理账号」页能看到上次备份的结果，失败或超过一天半没备份会标红。

另外把服务器上的 `.env` 自己保存一份，它不在备份里。

## 6. 恢复备份

```bash
sudo systemctl stop stardew-qa
sudo ls /opt/stardew-qa/backups
cd /opt/stardew-qa && sudo -u stardew .venv/bin/python scripts/restore_db.py backups/要恢复的文件.db.gz
sudo systemctl start stardew-qa
```

现在的数据库不会删，会改名为 `data/app.db.before-restore-时间`。确认没问题后再自己删掉。建议上线后先演练一次。

## 7. 更新网站

在电脑上提交改动，重新打包并上传 `site.tar.gz`，然后在服务器上运行：

```bash
rm -rf /root/site && mkdir /root/site && tar xf /root/site.tar.gz -C /root/site
sudo bash /root/site/deploy/setup.sh 你的域名
```

它会先备份再更新，不会动 `.env`、数据库和敏感词表。

## 出问题时

| 情况 | 看哪里 |
|---|---|
| 网站打不开 | `sudo systemctl status stardew-qa caddy` |
| 网站报错、小谷连不上 | `sudo journalctl -u stardew-qa -n 50 --no-pager` |
| HTTPS 证书没申请下来 | `sudo journalctl -u caddy -n 50 --no-pager`，多半是域名没解析好或 80、443 没放行 |
