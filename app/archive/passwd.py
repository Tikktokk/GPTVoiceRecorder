"""Create the owner password hash:  python -m app.archive.passwd > secrets/owner_password_hash

Reads the password twice from the terminal (never from argv or the environment).
"""

from __future__ import annotations

import getpass
import sys

from app.archive.auth import hash_password


def main() -> int:
    pw = getpass.getpass("Owner password (12+ characters): ")
    if pw != getpass.getpass("Repeat: "):
        print("passwords differ", file=sys.stderr)
        return 1
    try:
        print(hash_password(pw))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
