# 星露谷问答社

中文社区站：资料来自[星露谷物语官方中文 Wiki](https://zh.stardewvalleywiki.com/)，用户可以发帖，也可以问站内 AI。AI 只根据已同步的 Wiki 条目生成答案。

## 运行

需要 Python 3.10+。

```powershell
cd $env:USERPROFILE\stardew-qa
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"
python -m app.ingest
python -m uvicorn app.main:app --reload --port 8000
```

第二条 python 命令会打印一串随机字符，填到 `.env` 的 `SESSION_SECRET=` 后面。没填网站不会启动。

## 放到服务器上

看 [deploy/README.md](deploy/README.md)。服务器只装 `requirements-server.txt`，不需要 Ollama 和显卡。

## 账号和管理

- 设管理员：`python scripts/make_admin.py 用户名`。管理员在「我的」里能看到「管理账号」和「审核和举报」。
- 敏感词表在 `data/sensitive_words.txt`，每行一个词，保存后马上生效。
- 绑定邮箱和用邮箱找回密码，需要在 `.env` 里填 `SMTP_HOST`、`SMTP_FROM` 等发信设置，再重启网站。没填就不显示邮箱入口。

浏览器打开 http://127.0.0.1:8000

首次 `python -m app.ingest` 会从 `https://zh.stardewvalleywiki.com/mediawiki/api.php` 拉取核心条目和分类页面。也可以在网站上点「同步官方 Wiki」。

## AI

小谷回答一个问题分四步：在本地 Wiki 库（SQLite）里检索，整理成要点，让大模型只根据要点写答案，再检查答案里的数字和名称是不是都来自要点。通不过检查就不显示。

大模型在 `.env` 里选，改完重启网站：

- `CHAT_PROVIDER=cloud`：用阿里云百炼，填 `CLOUD_API_KEY` 和 `CLOUD_BASE_URL`，默认模型是 `qwen3.8-flash`，已关闭思考模式。服务器不用装 Ollama，也不用显卡。发出去的只有这一句问题和 Wiki 要点。
- `CHAT_PROVIDER=ollama`：用本机模型，先运行 `ollama pull granite3.2:8b`。

检查答题质量：

```powershell
python scripts/check_answers.py
```

它会用当前选的模型回答 15 道验收题。用云端模型时会产生少量费用。
