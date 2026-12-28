"""发邮件。.env 里没填发信服务时 enabled() 是 False，网站不显示任何邮箱入口。"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from . import limits

SITE_NAME = "星露谷问答社"
log = logging.getLogger("uvicorn.error")


class MailError(Exception):
    pass


def _setting(name: str) -> str:
    return os.getenv(name, "").strip()


def enabled() -> bool:
    return bool(_setting("SMTP_HOST") and _setting("SMTP_FROM"))


def daily_rule() -> tuple[tuple[int, int], ...]:
    try:
        total = int(_setting("MAIL_DAILY_LIMIT") or 200)
    except ValueError:
        total = 200
    return ((max(1, total), limits.DAY),)


def send(to: str, subject: str, text: str) -> None:
    """发不出去就抛 MailError。日志里不写收件地址和内容。"""
    try:
        limits.hit("mail_total", "all", "", daily_rule())
    except limits.RateLimited as error:
        log.warning("今天的邮件已经发到上限（MAIL_DAILY_LIMIT）")
        raise MailError from error
    message = EmailMessage()
    message["Subject"] = f"{subject} - {SITE_NAME}"
    message["From"] = formataddr((SITE_NAME, _setting("SMTP_FROM")))
    message["To"] = to
    message.set_content(text)
    host = _setting("SMTP_HOST")
    try:
        port = int(_setting("SMTP_PORT") or 465)
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port, timeout=10)
        with server:
            # 除了本机的发信程序，一律加密，不然密码会明文传出去。
            if port != 465 and host not in ("127.0.0.1", "localhost"):
                server.starttls(context=ssl.create_default_context())
            if _setting("SMTP_USER"):
                server.login(_setting("SMTP_USER"), _setting("SMTP_PASSWORD"))
            server.send_message(message)
    except (OSError, smtplib.SMTPException, ValueError) as error:
        log.error("邮件没有发出去：%s", type(error).__name__)
        raise MailError from error


def send_quietly(to: str, subject: str, text: str) -> None:
    """放在后台发，失败只记日志。"""
    try:
        send(to, subject, text)
    except MailError:
        pass
