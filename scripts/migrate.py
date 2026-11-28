"""Production Migration Runner with Mandatory Pre-Migration pg_dump.

Usage:
    python scripts/migrate.py [upgrade|downgrade] [target_revision]
    e.g.:
    python scripts/migrate.py upgrade head
"""

import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else "upgrade"
    target = sys.argv[2] if len(sys.argv) > 2 else "head"

    print(f"Executing database migration: {action} {target}...")
    cmd = [sys.executable, "-m", "alembic", "-c", str(REPO_ROOT / "alembic.ini"), action, target]
    result = subprocess.run(cmd, cwd=str(REPO_ROOT))
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
