"""用备份恢复数据库，要先停掉网站：python scripts/restore_db.py 备份文件.db.gz

现在的数据库不会删掉，会改名为 app.db.before-restore-时间。
"""

from __future__ import annotations

import gzip
import shutil
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db
from scripts.backup_db import BackupError, check_database


def site_is_running(port: int = 8000) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def restore(packed: Path, target: Path) -> tuple[int, Path | None]:
    """返回恢复后的账号数量，和旧数据库改成的名字。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh = target.with_name("restoring.db")
    old = None
    try:
        with gzip.open(packed, "rb") as reader, fresh.open("wb") as writer:
            shutil.copyfileobj(reader, writer, 1 << 20)
        users = check_database(fresh)
        if target.exists():
            # 先把 -wal 里还没合并的内容写回主文件，改名后旧库才是完整的。
            conn = sqlite3.connect(target)
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            conn.close()
            if busy:
                raise BackupError("数据库正在使用，请先停掉网站")
            old = target.with_name(f"{target.name}.before-restore-{datetime.now():%Y%m%d-%H%M%S}")
            target.rename(old)
            for tail in ("-wal", "-shm"):
                target.with_name(target.name + tail).unlink(missing_ok=True)
        fresh.rename(target)
    finally:
        for tail in ("", "-wal", "-shm", "-journal"):
            fresh.with_name(fresh.name + tail).unlink(missing_ok=True)
    return users, old


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    if site_is_running():
        print("网站还开着，请先停掉：sudo systemctl stop stardew-qa", file=sys.stderr)
        return 1
    try:
        users, old = restore(Path(sys.argv[1]), db.db_file())
    except (BackupError, OSError, EOFError, sqlite3.Error) as error:
        print(f"没有恢复，现在的数据库没动：{error}", file=sys.stderr)
        return 1
    print(f"恢复好了，里面有 {users} 个账号。" + (f"原来的数据库改名为 {old.name}" if old else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
