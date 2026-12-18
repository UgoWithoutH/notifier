"""Sends one email when at least one job of the current GitHub Actions run failed.

Run by the last job of .github/workflows/diversification.yml ("failure_alert", `if: always()`): lists the run's jobs
through the GitHub API (so new jobs are covered without any list to maintain) and reports those that failed.

Required env vars: GITHUB_TOKEN (needs `actions: read`), GITHUB_REPOSITORY, GITHUB_RUN_ID, SMTP_HOST, SMTP_USER,
SMTP_PASSWORD, EMAIL_TO (SMTP_PORT/EMAIL_FROM optional, see shared/notifier.py). Optional: ALERT_JOB_NAME (this job,
ignored in the report).
"""

import logging
import os
import sys

import requests

from shared.notifier import send_workflow_failure_email

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("send_workflow_failure_email")


def _failed_jobs(repository: str, run_id: str, token: str, ignored_job: str) -> list:
    failed = []
    page = 1
    while True:
        response = requests.get(
            f"https://api.github.com/repos/{repository}/actions/runs/{run_id}/jobs",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"per_page": 100, "page": page, "filter": "latest"},
            timeout=30,
        )
        response.raise_for_status()
        jobs = response.json().get("jobs", [])
        for job in jobs:
            if job.get("name") == ignored_job or job.get("conclusion") != "failure":
                continue
            steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
            failed.append((job["name"], steps))
        if len(jobs) < 100:
            return failed
        page += 1


def run() -> int:
    repository = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    run_url = f"https://github.com/{repository}/actions/runs/{run_id}"
    try:
        failed = _failed_jobs(repository, run_id, os.environ["GITHUB_TOKEN"], os.environ.get("ALERT_JOB_NAME", ""))
    except Exception as exc:
        log.exception("Could not list the jobs of the run.")
        failed = [("Impossible de lire l'état des jobs du workflow : " + str(exc), [])]
    if not failed:
        log.info("No failed job.")
        return 0
    log.error("Failed jobs: %s", failed)
    return 0 if send_workflow_failure_email(failed, run_url) else 1


if __name__ == "__main__":
    sys.exit(run())
