"""One-off seeding of the persisted state files of a platform on a fresh runner cache.

Some state files hold history that can NOT be rebuilt from the platform's API (dated snapshots of the loan statuses /
rates, ISIN -> originator mapping...). They were built by local runs before the platform moved to GitHub Actions: they
are stored once, base64-encoded, in a repository secret (JSON {file name: content}) and written here when the file is
missing (empty cache). Existing files are never overwritten.

Usage: python -m scripts.seed_state_files <ENV VAR holding the seed>
"""

import base64
import json
import os
import sys
from pathlib import Path

DIVERSIFICATION_DIR = Path(__file__).resolve().parent.parent / "diversification"


def main(env_var: str) -> None:
    seed = os.environ.get(env_var, "").strip()
    if not seed:
        print(f"{env_var} not set - nothing to seed.")
        return
    files = json.loads(base64.b64decode(seed).decode("utf-8"))
    for name, content in files.items():
        target = DIVERSIFICATION_DIR / Path(name).name
        if target.exists():
            print(f"{target.name}: already present, kept.")
            continue
        target.write_text(content, encoding="utf-8")
        print(f"{target.name}: seeded ({len(content)} characters).")


if __name__ == "__main__":
    main(sys.argv[1])
