"""Rebuild the database from scratch: `python -m db.reset` (same as `python -m db.init --reset`)."""

from db.init import init_db


def main() -> None:
    path = init_db(reset=True)
    print(f"database reset: {path}")


if __name__ == "__main__":
    main()
