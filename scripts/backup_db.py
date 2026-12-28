"""备份数据库：python scripts/backup_db.py [--local]

网站开着也能备份。备份放在 backups 文件夹，留最近 14 份；
.env 里填了 BACKUP_OSS_* 时，再传一份到阿里云 OSS。
--local 只备份到本机，不上传，也不更新「管理账号」页上的备份状态。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

from app import db

KEEP = 14
FOLDER = ROOT / "backups"
_OSS_NAMES = ("BACKUP_OSS_ENDPOINT", "BACKUP_OSS_BUCKET", "BACKUP_OSS_KEY_ID", "BACKUP_OSS_KEY_SECRET")


class BackupError(Exception):
    pass


def check_database(path: Path) -> int:
    """确认文件完好，返回账号数量。"""
    conn = sqlite3.connect(path)
    try:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise BackupError("数据库文件有损坏")
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise BackupError(f"数据库读不出来（{error}）") from error
    finally:
        conn.close()


def make_backup(source: Path, folder: Path, keep: int = KEEP) -> Path:
    if not source.is_file():
        raise BackupError(f"找不到数据库 {source}")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"stardew-{datetime.now():%Y%m%d-%H%M%S}.db.gz"
    plain, packed = folder / "making.db", folder / "making.db.gz"
    try:
        plain.unlink(missing_ok=True)
        # 用 SQLite 自己的备份接口，正在写入的数据也不会只抄到一半。
        old, new = sqlite3.connect(source), sqlite3.connect(plain)
        try:
            old.backup(new)
        finally:
            new.close()
            old.close()
        check_database(plain)
        with plain.open("rb") as reader, gzip.open(packed, "wb", compresslevel=6) as writer:
            shutil.copyfileobj(reader, writer, 1 << 20)
        # 读一遍压缩包，尾部的校验码不对就会报错。
        with gzip.open(packed, "rb") as reader:
            while reader.read(1 << 20):
                pass
        if os.name != "nt":
            packed.chmod(0o600)
        packed.replace(folder / name)
    finally:
        plain.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)
    ours = sorted(path for path in folder.iterdir() if re.fullmatch(r"stardew-\d{8}-\d{6}\.db\.gz", path.name))
    for path in ours[:-keep]:
        path.unlink()
    return folder / name


def upload(path: Path) -> bool:
    """传到 OSS。四项都没填返回 False，只填了一部分算出错。"""
    endpoint, bucket, key_id, secret = values = [os.getenv(name, "").strip() for name in _OSS_NAMES]
    if not any(values):
        return False
    missing = [name for name, value in zip(_OSS_NAMES, values) if not value]
    if missing:
        raise BackupError("没有传到 OSS，.env 里还缺 " + "、".join(missing))
    host = endpoint.removeprefix("https://").strip("/")
    region = re.fullmatch(r"oss-([a-z0-9-]+?)(?:-internal)?\.aliyuncs\.com", host)
    if not region:
        raise BackupError("没有传到 OSS，BACKUP_OSS_ENDPOINT 应该像 oss-cn-shanghai.aliyuncs.com")
    import alibabacloud_oss_v2 as oss

    config = oss.config.load_default()
    config.credentials_provider = oss.credentials.StaticCredentialsProvider(key_id, secret)
    config.region = region.group(1)
    config.endpoint = f"https://{host}"
    try:
        oss.Client(config).put_object_from_file(oss.PutObjectRequest(bucket=bucket, key=f"stardew-qa/{path.name}"), str(path))
    except Exception as error:
        inner = error.unwrap() if hasattr(error, "unwrap") else None
        reason = getattr(inner, "code", "") or type(inner or error).__name__
        raise BackupError(f"没有传到 OSS（{reason}）") from None
    return True


def write_status(source: Path, ok: bool, message: str) -> None:
    """记下结果，「管理账号」页会显示。"""
    status = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ok": ok, "message": message}
    (source.parent / "backup_status.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    load_dotenv(ROOT / ".env")
    source = db.db_file()
    if "--local" in sys.argv[1:]:
        try:
            print(f"备份好了：{make_backup(source, FOLDER)}")
            return 0
        except (BackupError, OSError, EOFError, sqlite3.Error) as error:
            print(f"备份失败：{error}", file=sys.stderr)
            return 1
    made = None
    try:
        made = make_backup(source, FOLDER)
        uploaded = upload(made)
    except (BackupError, OSError, EOFError, sqlite3.Error) as error:
        message = f"{'本机备份好了，但' if made else '备份失败：'}{error}"
        write_status(source, False, message)
        print(message, file=sys.stderr)
        return 1
    message = "本机和 OSS 都有" if uploaded else "只存在本机，没有异地备份"
    write_status(source, True, message)
    print(f"备份好了：{made}（{made.stat().st_size / 1_000_000:.1f} MB，{message}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
