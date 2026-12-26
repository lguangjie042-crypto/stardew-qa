"""注册用的图片验证码。

答案由密钥和随机编号算出来，不放进网页、cookie 或数据库；每个编号只能提交一次。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import random
import secrets
import time

from PIL import Image, ImageDraw, ImageFont

from . import limits
from .auth import session_secret

LETTERS = "ACDEFHJKMNPRTUVWXY3679"  # 去掉了 0/O、1/I/L、2/Z、4/A、5/S、8/B 这些难分的
LENGTH = 5
LIFETIME = 30 * limits.MINUTE
WIDTH, HEIGHT = 200, 64


def _digest(kind: str, value: str) -> bytes:
    return hmac.new(session_secret().encode(), f"captcha-{kind}:{value}".encode(), hashlib.sha256).digest()


def new_token() -> str:
    body = f"{int(time.time())}-{secrets.token_hex(8)}"
    return f"{body}-{_digest('sign', body).hex()[:32]}"


def valid_token(token: str) -> bool:
    """编号是本站发出的，并且没过期。"""
    body, _, sign = token.rpartition("-")
    if not token.isascii() or not hmac.compare_digest(sign, _digest("sign", body).hex()[:32]):
        return False
    return 0 <= time.time() - int(body.split("-")[0]) <= LIFETIME


def answer(token: str) -> str:
    return "".join(LETTERS[byte % len(LETTERS)] for byte in _digest("answer", token)[:LENGTH])


def passed(token: str, typed: str) -> bool:
    """验过一次就作废，不管对错。"""
    if not valid_token(token):
        return False
    try:
        limits.hit("captcha_used", token, "")
    except limits.RateLimited:
        return False
    return hmac.compare_digest(typed.strip().upper().encode(), answer(token).encode())


def picture(token: str) -> bytes:
    # 同一个编号每次画得一样，免得有人反复下载来抵消干扰。
    dice = random.Random(_digest("draw", token))
    image = Image.new("RGB", (WIDTH, HEIGHT), (253, 244, 227))
    for index, letter in enumerate(answer(token)):
        tile = Image.new("L", (60, 60), 0)
        font = ImageFont.load_default(dice.randint(36, 44))
        ImageDraw.Draw(tile).text((30, 30), letter, font=font, fill=255, anchor="mm")
        tile = tile.rotate(dice.uniform(-24, 24), resample=Image.Resampling.BICUBIC)
        ink = (dice.randint(60, 130), dice.randint(35, 80), dice.randint(15, 60))
        image.paste(ink, (index * 36 + dice.randint(-4, 2), dice.randint(-4, 6)), tile)
    draw = ImageDraw.Draw(image)
    for _ in range(3):
        points = [(x, dice.randint(8, HEIGHT - 8)) for x in range(-10, WIDTH + 40, 42)]
        draw.line(points, fill=(dice.randint(90, 160), dice.randint(60, 100), 50), width=2, joint="curve")
    for _ in range(160):
        spot = (dice.randrange(WIDTH), dice.randrange(HEIGHT))
        draw.point(spot, fill=(dice.randint(90, 180), dice.randint(60, 120), 60))
    bend, start = dice.uniform(3, 5), dice.uniform(0, 6)
    source, result = image, Image.new("RGB", image.size, (253, 244, 227))
    for x in range(WIDTH):
        shift = round(bend * math.sin(x / 17 + start))
        result.paste(source.crop((x, 0, x + 1, HEIGHT)), (x, shift))
    out = io.BytesIO()
    result.save(out, "PNG")
    return out.getvalue()
