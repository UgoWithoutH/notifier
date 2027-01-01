"""Logs into Lendermarket from this PC, where the security check passes (it does not on a GitHub runner), and sends the
session to the GitHub secret LENDERMARKET_SESSION, for the bot and the diversification report.

The bot keeps that session alive as long as it runs at least every 2 h: run this again once it has expired.

    python -m monitors.lendermarket_send_session

Reads LENDERMARKET_EMAIL/PASSWORD/TOTP_SECRET from to_ignore (or .env). Needs the GitHub CLI, logged in.
"""

import json
import subprocess
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SECRET_NAME = "LENDERMARKET_SESSION"

load_dotenv()
# Loaded before the project import below: the bot reads its settings at import time.
load_dotenv(ROOT / "to_ignore")

from monitors import lendermarket_invest_bot as bot  # noqa: E402


def main() -> None:
    session = requests.Session()
    investor_id = bot.login(session)
    state = json.dumps(bot.lendermarket_session_state(session, investor_id))
    # Through stdin: the session must not show in the process list.
    subprocess.run(["gh", "secret", "set", SECRET_NAME], input=state, text=True, check=True, cwd=ROOT)
    print(f"Session sent to the GitHub secret {SECRET_NAME}. Run the bot within 2 h so that it stays alive.")


if __name__ == "__main__":
    main()
