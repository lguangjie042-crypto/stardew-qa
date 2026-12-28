from __future__ import annotations

import os
import re
import socketserver
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes, policy
from unittest import mock

from app import captcha, email_codes, mailer
from tests.site_case import PASSWORD, SiteCase

MAIL_ON = {"SMTP_HOST": "127.0.0.1", "SMTP_FROM": "site@example.com", "SMTP_USER": "", "SMTP_PORT": "1"}


class CaptchaTest(SiteCase):
    def test_register_needs_a_correct_captcha(self) -> None:
        page = self.register(self.client(), "小明同学", captcha_text="xxxxx")
        self.assertEqual(page.status_code, 400)
        self.assertIn("验证码不对", page.text)
        self.assertIn('value="小明同学"', page.text)
        self.assertEqual(self.register(self.client(), "小明同学", captcha_id="", captcha_text="").status_code, 400)
        self.assertEqual(self.rows("SELECT id FROM users"), [])

    def test_page_form_works_and_ignores_case_and_spaces(self) -> None:
        client = self.client()
        token = re.search(r'name="captcha_id" value="([^"]+)"', client.get("/me").text).group(1)
        self.assertEqual(client.get(f"/captcha/{token}.png").headers["content-type"], "image/png")
        typed = f" {captcha.answer(token).lower()} "
        self.assertEqual(self.register(client, "小明同学", captcha_id=token, captcha_text=typed).status_code, 303)

    def test_captcha_works_once_even_in_parallel(self) -> None:
        token = captcha.new_token()
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _n: captcha.passed(token, captcha.answer(token)), range(8)))
        self.assertEqual(sum(results), 1)
        guessed = captcha.new_token()
        self.assertFalse(captcha.passed(guessed, "xxxxx"))
        self.assertFalse(captcha.passed(guessed, captcha.answer(guessed)))

    def test_forged_and_expired_tokens_are_refused(self) -> None:
        token = captcha.new_token()
        for bad in ("", "a", "1-2-3", token[:-1] + ("0" if token[-1] != "0" else "1"), "9" + token, "中-文-字"):
            self.assertFalse(captcha.valid_token(bad), bad)
        self.assertEqual(self.client().get("/captcha/1-2-3.png").status_code, 404)
        later = captcha.time.time() + captcha.LIFETIME + 5
        with mock.patch.object(captcha.time, "time", return_value=later):
            self.assertFalse(captcha.passed(token, captcha.answer(token)))

    def test_answer_is_not_in_the_page_and_picture_is_stable(self) -> None:
        token = captcha.new_token()
        self.assertEqual(captcha.picture(token), captcha.picture(token))
        page = self.client().get("/me").text
        shown = re.search(r'name="captcha_id" value="([^"]+)"', page).group(1)
        self.assertNotIn(captcha.answer(shown), page)


class EmailTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.dict(os.environ, MAIL_ON)
        patch.start()
        self.addCleanup(patch.stop)
        self.sent: list[tuple[str, str, str]] = []
        patch = mock.patch.object(mailer, "send", side_effect=lambda *mail: self.sent.append(mail))
        patch.start()
        self.addCleanup(patch.stop)
        self.a, self.b = self.client("203.0.113.1"), self.client("203.0.113.2")
        self.register(self.a, "小明同学")
        self.register(self.b, "小红同学")

    def last_code(self) -> str:
        return re.search(r"验证码：(\d{6})", self.sent[-1][2]).group(1)

    def wait(self) -> None:
        """跳过「每分钟 1 封」的间隔。"""
        self.sql("DELETE FROM rate_hits")

    def ask(self, client, email: str, password: str = PASSWORD) -> str:
        return client.post("/me/email", data={"email": email, "password": password}).headers["location"]

    def bind(self, client, email: str) -> str:
        self.wait()
        self.ask(client, email)
        return client.post("/me/email/confirm", data={"code": self.last_code()}).headers["location"]

    def emails(self) -> list:
        return [r["email"] for r in self.rows("SELECT email FROM users ORDER BY id")]

    def forgot(self, account: str, client=None):
        return (client or self.client("198.51.100.1")).post("/me/forgot/email", data={"account": account})

    def reset(self, account: str, code: str, password: str = "new-pass-9", client=None):
        data = {"account": account, "code": code, "new_password": password}
        return (client or self.client("198.51.100.1")).post("/me/forgot/email/confirm", data=data)

    # ---- 没开通发信服务 ----

    def test_nothing_shows_without_mail_service(self) -> None:
        with mock.patch.dict(os.environ, {"SMTP_HOST": ""}):
            self.assertNotIn("邮箱", self.a.get("/me").text + self.a.get("/me/settings").text)
            self.assertNotIn("邮箱", self.client().get("/me/forgot").text)
            for path, data in (
                ("/me/email", {"email": "a@example.com", "password": PASSWORD}),
                ("/me/email/confirm", {"code": "123456"}),
                ("/me/email/remove", {"password": PASSWORD}),
                ("/me/forgot/email", {"account": "小明同学"}),
                ("/me/forgot/email/confirm", {"account": "小明同学", "code": "123456", "new_password": "abcdef"}),
            ):
                self.assertEqual(self.a.post(path, data=data).status_code, 404, path)

    # ---- 绑定 ----

    def test_bind_email(self) -> None:
        self.assertIn("还没有绑定邮箱", self.a.get("/me").text)
        self.assertIn("notice=", self.ask(self.a, " Ming@Example.com "))
        self.assertEqual(self.emails(), [None, None])
        self.assertEqual(self.sent[0][0], "ming@example.com")
        self.assertIn("ming@example.com", self.a.get("/me/settings").text)
        self.assertIn("notice=", self.a.post("/me/email/confirm", data={"code": self.last_code()}).headers["location"])
        self.assertEqual(self.emails(), ["ming@example.com", None])
        self.assertNotIn("还没有绑定邮箱", self.a.get("/me").text)
        for page in (self.b.get("/u/1"), self.client().get("/u/1")):
            self.assertNotIn("example.com", page.text)

    def test_bind_needs_password_and_valid_address(self) -> None:
        self.assertIn("error=", self.ask(self.a, "ming@example.com", "wrong"))
        for bad in ("x", "a@b", "a b@example.com", "a@example.com\nBcc: c@example.com", "a@example.com,b@example.com"):
            self.assertIn("error=", self.ask(self.a, bad), bad)
        self.assertEqual(self.sent, [])

    def test_one_email_for_one_account(self) -> None:
        self.bind(self.a, "same@example.com")
        self.assertIn("error=", self.bind(self.b, "SAME@example.com"))
        self.assertEqual(self.emails(), ["same@example.com", None])

    def test_wrong_codes_run_out(self) -> None:
        self.ask(self.a, "ming@example.com")
        code = self.last_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.a.post("/me/email/confirm", data={"code": wrong})
        self.assertIn("error=", self.a.post("/me/email/confirm", data={"code": code}).headers["location"])
        self.assertEqual(self.emails(), [None, None])

    def test_parallel_guesses_are_counted(self) -> None:
        code = email_codes.create(1, "bind", "ming@example.com")
        wrong = "000000" if code != "000000" else "111111"
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _n: email_codes.use(1, "bind", wrong), range(12)))
        self.assertEqual(self.rows("SELECT tries FROM email_codes")[0]["tries"], 5)

    def test_code_expires_and_is_not_stored(self) -> None:
        code = email_codes.create(1, "bind", "ming@example.com")
        self.assertNotIn(code, [str(value) for value in self.rows("SELECT * FROM email_codes")[0]])
        self.assertEqual(email_codes.use(2, "bind", code), "")
        self.assertEqual(email_codes.use(1, "reset", code), "")
        with mock.patch.object(email_codes.time, "time", return_value=email_codes.time.time() + 601):
            self.assertEqual(email_codes.use(1, "bind", code), "")
        self.assertEqual(email_codes.use(1, "bind", code), "ming@example.com")
        self.assertEqual(email_codes.use(1, "bind", code), "")

    def test_change_and_remove_warn_the_old_address(self) -> None:
        self.bind(self.a, "old@example.com")
        self.bind(self.a, "new@example.com")
        self.assertEqual((self.sent[-1][0], self.emails()[0]), ("old@example.com", "new@example.com"))
        self.assertIn("error=", self.a.post("/me/email/remove", data={"password": "wrong"}).headers["location"])
        self.a.post("/me/email/remove", data={"password": PASSWORD})
        self.assertEqual((self.sent[-1][0], self.emails()[0]), ("new@example.com", None))

    def test_failed_mail_is_reported(self) -> None:
        with mock.patch.object(mailer, "send", side_effect=mailer.MailError):
            self.assertIn("error=", self.ask(self.a, "ming@example.com"))
        self.assertEqual(self.rows("SELECT 1 FROM email_codes"), [])

    # ---- 找回密码 ----

    def test_reset_password_by_email(self) -> None:
        self.bind(self.a, "ming@example.com")
        for account in ("小明同学", "@0001", "Ming@example.com"):
            self.wait()
            self.forgot(account)
            self.assertEqual(self.sent[-1][0], "ming@example.com", account)
        short = self.reset("小明同学", self.last_code(), "123")
        self.assertEqual(short.status_code, 400)
        page = self.reset("小明同学", self.last_code())
        self.assertIn("已重置", page.text)
        self.assertEqual(self.login(self.client(), "小明同学").status_code, 400)
        self.assertEqual(self.login(self.client(), "小明同学", "new-pass-9").status_code, 303)
        self.assertEqual(self.reset("小明同学", self.last_code()).status_code, 400)

    def test_reset_page_does_not_reveal_accounts(self) -> None:
        self.bind(self.a, "ming@example.com")
        self.wait()
        count = len(self.sent)
        pages = {}
        for name in ("小明同学", "小红同学", "没有这人", "nobody@example.com"):
            page = self.forgot(name)
            pages[name] = (page.status_code, page.text.replace(name, "X"))
            self.assertEqual(self.forgot(name).status_code, 429, name)
            wrong = self.reset(name, "12345x")
            self.assertEqual(wrong.status_code, 400)
            self.assertIn("验证码不对或已过期", wrong.text)
        self.assertEqual(len(set(pages.values())), 1)
        self.assertEqual(len(self.sent), count + 1)

    def test_disabled_account_cannot_reset(self) -> None:
        self.bind(self.a, "ming@example.com")
        self.sql("UPDATE users SET disabled=1 WHERE id=1")
        self.wait()
        count = len(self.sent)
        self.forgot("小明同学")
        self.assertEqual(len(self.sent), count)

    def test_code_dies_with_the_old_binding(self) -> None:
        self.bind(self.a, "old@example.com")
        self.wait()
        self.forgot("小明同学")
        code = self.last_code()
        self.bind(self.a, "new@example.com")
        self.assertEqual(self.reset("小明同学", code).status_code, 400)

    def test_mail_flood_is_limited(self) -> None:
        self.bind(self.a, "ming@example.com")
        self.wait()
        self.assertEqual([self.forgot(f"路人{n}").status_code for n in range(11)], [200] * 10 + [429])
        self.wait()
        for n in range(5):
            self.sql("UPDATE rate_hits SET at=at-61")
            self.assertEqual(self.forgot("小明同学", self.client(f"198.51.100.{n}")).status_code, 200)
        self.sql("UPDATE rate_hits SET at=at-61")
        self.assertEqual(self.forgot("小明同学", self.client("198.51.100.9")).status_code, 429)

    # ---- 改密码后其他设备退出 ----

    def test_password_change_signs_out_other_devices(self) -> None:
        other = self.client("203.0.113.9")
        self.login(other, "小明同学")
        self.a.post("/me/password", data={"old_password": PASSWORD, "new_password": "changed-1"})
        self.assertEqual(self.a.get("/me/settings").status_code, 200)
        self.assertEqual(other.get("/me/settings").status_code, 303)
        self.assertEqual(self.b.get("/me/settings").status_code, 200)

    def test_reset_signs_out_and_clears_the_login_lock(self) -> None:
        self.bind(self.a, "ming@example.com")
        self.wait()
        home = self.client("198.51.100.1")
        for _ in range(9):
            self.login(home, "小明同学", "wrong")
        self.assertEqual(self.login(home, "小明同学").status_code, 429)
        self.forgot("小明同学")
        self.reset("小明同学", self.last_code())
        self.assertEqual(self.a.get("/me/settings").status_code, 303)
        self.assertEqual(self.login(home, "小明同学", "new-pass-9").status_code, 303)


class FakeSmtp(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        say = lambda text: self.wfile.write(text.encode() + b"\r\n")
        say("220 test")
        while line := self.rfile.readline().strip().upper():
            if line.startswith(b"DATA"):
                say("354 go")
                body = b""
                while (row := self.rfile.readline()) != b".\r\n":
                    body += row
                self.server.mails.append(body)
            if line.startswith(b"QUIT"):
                say("221 bye")
                return
            say("250 ok")


class MailerTest(SiteCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeSmtp)
        self.server.mails = []
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patch = mock.patch.dict(os.environ, {**MAIL_ON, "SMTP_PORT": str(self.server.server_address[1])})
        patch.start()
        self.addCleanup(patch.stop)

    def test_sends_a_readable_mail(self) -> None:
        mailer.send("ming@example.com", "重置密码的验证码", "验证码：123456")
        mail = message_from_bytes(self.server.mails[0], policy=policy.default)
        self.assertEqual((mail["To"], mail["Subject"]), ("ming@example.com", "重置密码的验证码 - 星露谷问答社"))
        self.assertIn("site@example.com", mail["From"])
        self.assertIn("验证码：123456", mail.get_content())

    def test_daily_limit_and_broken_server(self) -> None:
        with mock.patch.dict(os.environ, {"MAIL_DAILY_LIMIT": "1"}):
            mailer.send("a@example.com", "x", "y")
            with self.assertRaises(mailer.MailError):
                mailer.send("a@example.com", "x", "y")
        with mock.patch.dict(os.environ, {"SMTP_PORT": "1"}), self.assertRaises(mailer.MailError):
            mailer.send("a@example.com", "x", "y")
        self.assertEqual(len(self.server.mails), 1)

    def test_remote_server_must_be_encrypted(self) -> None:
        with mock.patch.dict(os.environ, {"SMTP_HOST": "mail.example.com", "SMTP_USER": "u", "SMTP_PASSWORD": "p"}):
            with mock.patch.object(mailer.smtplib, "SMTP") as smtp:
                server = smtp.return_value
                server.__enter__.return_value = server
                server.starttls.side_effect = mailer.smtplib.SMTPNotSupportedError
                with self.assertRaises(mailer.MailError):
                    mailer.send("a@example.com", "x", "y")
                server.login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
