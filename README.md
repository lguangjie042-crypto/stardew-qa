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

首次 `python -m app.ingest` 会从 `https://zh.stardewvalleywiki.com/mediawiki/api.php` 拉取核心条目和分类页面。也可以用管理员账号在网站上点「同步官方 Wiki」，它在后台只更新改过的条目。官方 Wiki 有时要求真人验证，会拒绝程序下载，这时页面会说明原因，现有资料照常可用。

## AI

小谷回答一个问题分四步：在本地 Wiki 库（SQLite）里检索，整理成要点，让大模型只根据要点写答案，再检查答案里的数字和名称是不是都来自要点。通不过检查就不显示。

云端模型按字数收费，所以能不用就不用：

- 数量、名单、价格、送礼喜好、营业时间，要点里就是现成答案，程序直接回答，不调用大模型。
- 大模型答过的题会存 90 天，相同问题直接用。Wiki 资料、提示词或模型变了，旧答案自动作废；有人点「没帮助」也会作废。
- 每人每天最多用大模型问 `ASK_AI_PER_PERSON` 次（默认 3，管理员不限），全站每天最多 `ASK_DAILY_LIMIT` 次（默认 500）。
- 每次发给大模型的资料最多约 4000 字。

大模型在 `.env` 里选，改完重启网站：

- `CHAT_PROVIDER=cloud`：用阿里云百炼，填 `CLOUD_API_KEY` 和 `CLOUD_BASE_URL`，默认模型是 `qwen3.8-flash`，已关闭思考模式。服务器不用装 Ollama，也不用显卡。发出去的只有这一句问题和 Wiki 要点。
- `CHAT_PROVIDER=ollama`：用本机模型，先运行 `ollama pull granite3.2:8b`。只适合在自己电脑上免费试用，部署到服务器时用不到。

检查答题质量：

```powershell
python scripts/check_answers.py
```

默认只检查资料里有没有答案，不调用大模型，不花钱。加 `--ai 15` 挑 15 题让大模型答，加 `--ai` 全部都答。题目和每题必须出现的词在 `scripts/check_questions.txt`，可以直接往里加。

它会用当前选的模型回答 15 道验收题。用云端模型时会产生少量费用。
