"""Relance d'une boucle ("Boucle" / "Sonde boucle") : le cron ne la lance qu'au début de la plage horaire.

Dernière étape des jobs de robots et de sondes : si le job a échoué (LOOP_FAILED=true), ou si la boucle s'est
arrêtée à la limite de temps du job (LOOP_TIME_LIMIT=1), le workflow est relancé sur GitHub tant que "config
robots" le demande (boucle, plage encore ouverte, société active pour un robot ou choisie pour une sonde). Après
MAX_FAILURES échecs de suite depuis le début de la plage, plus rien jusqu'au prochain lancement du cron. Un robot
ou une sonde dont un seul des deux marchés est en boucle n'est pas relancé : son cron garde sa fréquence.

cron-job.org n'est pas interrogé (quota) : une boucle désactivée depuis la web app peut encore être relancée.

Usage : python -m shared.loop_relaunch <Plateforme> [--probe]
"""

import logging
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from shared.cron_schedule import CRON_JOB_TIMEZONE, in_run_window
from shared.robot_config import get_platform_config

log = logging.getLogger(__name__)

MAX_FAILURES = 3


def window_start(window: tuple | None, now: datetime) -> datetime:
    """Dernier début de la plage horaire (minuit sans plage)."""
    minutes = window[0] if window else 0
    start = now.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


def previous_failures(runs: list, since: datetime, current_run_id: str) -> int:
    """Runs en échec d'affilée juste avant celui-ci, depuis `since`. `runs` : ceux du workflow, du plus récent
    au plus ancien."""
    count = 0
    for run in runs:
        # en cours, ou en attente puis remplacé : ni un échec ni une réussite
        if str(run["id"]) == current_run_id or run["conclusion"] in (None, "cancelled", "skipped"):
            continue
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if created < since or run["conclusion"] not in ("failure", "timed_out"):
            break
        count += 1
    return count


def relaunch(platform: str, probe: bool, failed: bool) -> None:
    config = get_platform_config(platform)
    if probe:
        loop, companies = config.probe_cron_loop, bool(config.probe_companies)
        windows = [config.probe_market_window(market) for market in config.probe_served_markets()]
    else:
        # With one market looping and not the other, the cron keeps its frequency and launches the loop again.
        loop, companies = config.cron_loop, not config.disabled
        windows = [config.market_window(market) for market in config.served_markets()]
    now = datetime.now(ZoneInfo(CRON_JOB_TIMEZONE))
    if not loop or not companies or not any(in_run_window(window, now) for window in windows):
        log.info("%s: no relaunch (loop off, no company or outside the time window).", platform)
        return

    # "owner/repo/.github/workflows/x.yml@refs/heads/main"
    workflow = os.environ["GITHUB_WORKFLOW_REF"].split("@")[0].rsplit("/", 1)[-1]
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{workflow}"
    headers = {"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"}
    if failed:
        response = requests.get(f"{url}/runs", headers=headers, params={"per_page": 30}, timeout=30)
        response.raise_for_status()
        failures = 1 + previous_failures(
            response.json()["workflow_runs"], max(window_start(window, now) for window in windows),
            os.environ["GITHUB_RUN_ID"],
        )
        if failures >= MAX_FAILURES:
            log.error("%s: %d failed runs in a row, not relaunched before the next start.", platform, failures)
            return
    requests.post(
        f"{url}/dispatches", headers=headers, json={"ref": os.environ["GITHUB_REF_NAME"]}, timeout=30,
    ).raise_for_status()
    log.info("%s: %s relaunched (%s).", platform, workflow, "failed run" if failed else "job time limit")


def main(argv: list) -> None:
    failed = os.environ.get("LOOP_FAILED") == "true"
    # Nothing to read for the usual successful run.
    if failed or os.environ.get("LOOP_TIME_LIMIT") == "1":
        relaunch(argv[0], "--probe" in argv[1:], failed)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    main(sys.argv[1:])
