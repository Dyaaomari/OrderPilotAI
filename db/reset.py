"""Rebuild the database from scratch: `python -m db.reset` (same as `python -m db.init --reset`)."""

from courier_api.main import resolve_sandbox_db_path
from db.connection import checkpoint_path
from db.init import init_db


def main() -> None:
    path = init_db(reset=True)
    # Leftover sandbox events and paused threads would refer to the old database.
    for stale in (resolve_sandbox_db_path(), checkpoint_path()):
        for suffix in ("", "-wal", "-shm"):
            stale.with_name(stale.name + suffix).unlink(missing_ok=True)
    print(f"database reset: {path}")


if __name__ == "__main__":
    main()
