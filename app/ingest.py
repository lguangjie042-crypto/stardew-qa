from .db import init_db
from . import wiki_sync


def main() -> None:
    init_db()
    try:
        print(wiki_sync.run())
    except wiki_sync.SyncError as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
