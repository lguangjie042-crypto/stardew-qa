"""把一个已注册的账号设为管理员：python scripts/make_admin.py 用户名"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import connect, init_db


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    init_db()
    conn = connect()
    changed = conn.execute("UPDATE users SET role='admin' WHERE username=?", (sys.argv[1],)).rowcount
    conn.commit()
    conn.close()
    print("已设为管理员。" if changed else "没有这个用户名，请先在网站上注册。")
    return 0 if changed else 1


if __name__ == "__main__":
    raise SystemExit(main())
