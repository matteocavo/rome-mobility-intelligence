"""External Persist monitor: reads GitHub Actions runs, keeps one GitHub issue per incident.

It talks to api.github.com only. It never dispatches, re-runs or cancels a workflow and never
contacts Databricks, the Warehouse, Neon or the Render backend. See docs/PERSIST_MONITORING.md.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

REPO = "matteocavo/rome-mobility-intelligence"
OWNER = REPO.split("/")[0]
WORKFLOW_FILE = "persist-current-predictions.yml"
# A green workflow is not proof: this job and this step must have succeeded too.
PERSIST_JOB = "persist"
PERSIST_STEP = "Warm up, require readiness, persist idempotently"
API = f"https://api.github.com/repos/{REPO}"
RUNS_PATH = f"/actions/workflows/{WORKFLOW_FILE}/runs?branch=main"
ISSUES_PATH = (
    "/issues?state=all&creator=github-actions%5Bbot%5D&sort=created&direction=desc&per_page=100"
)
BOT = "github-actions[bot]"
DOC_URL = f"https://github.com/{REPO}/blob/main/docs/PERSIST_MONITORING.md"

MAX_AGE = timedelta(hours=4)
CYCLE = timedelta(hours=3)  # Databricks cadence; only used to estimate the missed cycles
# A run this recent may still succeed: Persist times out after 15 min, plus runner queue.
ACTIVE_GRACE = timedelta(minutes=30)
READ_DELAYS = (5, 15)
MAX_RESPONSE = 8 * 1024 * 1024
ROME = ZoneInfo("Europe/Rome")

MARKER = re.compile(
    r'<!-- rmi-persist-monitor \{"incident": (\d{1,20}), "since": "([0-9TZ:-]{20})", '
    r'"status": "(open|recovered)"\} -->'
)
RECOVERY_MARKER = "<!-- rmi-persist-monitor-recovery -->"


class MonitorError(RuntimeError):
    """Fixed category only; never a response body or the token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token, *, opener=None, sleep=time.sleep):
        if not token:
            raise MonitorError("missing_token")
        self.token = token
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        self.sleep = sleep

    def call(self, method, path, body=None):
        """Reads are retried; writes are sent once (the next check completes them)."""
        delays = READ_DELAYS if method == "GET" else ()
        for delay in (*delays, None):
            try:
                return self._once(method, path, body)
            except urllib.error.HTTPError as error:
                error.close()
                category, retry = f"github_http_{error.code}", error.code in {429, 500, 502, 503,
                                                                             504}
            except OSError:
                category, retry = "github_network_error", True
            except ValueError:
                category, retry = "github_invalid_json", True
            if delay is None or not retry:
                raise MonitorError(category) from None
            self.sleep(delay)

    def _once(self, method, path, body):
        request = urllib.request.Request(
            API + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "rmi-persist-monitor",
            },
        )
        with self.opener.open(request, timeout=20) as response:
            return json.loads(response.read(MAX_RESPONSE))


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def started(run):
    # Start of the latest attempt: stable, unlike updated_at, and at most ~15 min before the end.
    return parse_time(run["run_started_at"])


def read_runs(github):
    """Recent runs plus the latest green ones, which may be older than the recent page."""
    found = {}
    for query in ("&per_page=100", "&status=success&per_page=100"):
        for run in github.call("GET", RUNS_PATH + query)["workflow_runs"]:
            found[run["id"]] = run
    return sorted(found.values(), key=started)


class Persisted:
    """Tells whether a run really persisted, from the jobs of its latest attempt."""

    def __init__(self, github):
        self.github, self.known = github, {}

    def __call__(self, run):
        if run["conclusion"] != "success":
            return False
        if run["id"] not in self.known:
            self.known[run["id"]] = self._read(run["id"])
        return self.known[run["id"]]

    def _read(self, run_id):
        jobs = self.github.call("GET", f"/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
        if not jobs["jobs"]:
            # A completed run always has jobs: an incomplete answer proves nothing either way.
            raise MonitorError("jobs_not_available")
        return any(
            job["name"] == PERSIST_JOB
            and job["conclusion"] == "success"
            and any(
                step["name"] == PERSIST_STEP and step["conclusion"] == "success"
                for step in job.get("steps") or []
            )
            for job in jobs["jobs"]
        )


def last_success(runs, persisted):
    """Newest run that really persisted, walking back past green runs that did not."""
    for run in reversed(runs):
        if persisted(run):
            return run
    # Implausible for this repository: more likely an incomplete answer than an incident.
    raise MonitorError("no_valid_persist_found")


def diagnose(runs, success, now):
    """Only what GitHub shows since the last success. Returns (category, latest run or None)."""
    later = [run for run in runs if started(run) > started(success)]
    if not later:
        return "no_dispatch", None
    run = later[-1]
    age = now - started(run)
    if run["status"] != "completed":
        return ("active" if age <= ACTIVE_GRACE else "stuck"), run
    category = {
        "failure": "failed",
        "timed_out": "failed",
        "startup_failure": "failed",
        "skipped": "gate_closed",
        "cancelled": "cancelled",
        "success": "not_persisted",  # green, but rejected by Persisted
    }.get(run["conclusion"], "other")
    return (f"{category}_then_silent" if age > MAX_AGE else category), run


def when(moment):
    local = moment.astimezone(ROME)
    return f"{local:%d/%m/%Y %H:%M} ora italiana ({moment.astimezone(UTC):%d/%m %H:%M} UTC)"


def duration(delta):
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min"


NO_DISPATCH = """**Nessun dispatch ricevuto**: su GitHub non risulta alcun run Persist dopo quello.

Da GitHub questi casi sono indistinguibili, quindi la causa non è nota:

- run Databricks mai creati (trigger fermo o limite della piattaforma);
- un task a monte fallito;
- task 14 fallito (token, rete o metadati della sorgente);
- skip atteso (`skipped_stale_source`), che non lascia traccia su GitHub. Un solo skip porta \
l'intervallo a circa 6 ore, quindi basta a generare questo avviso.

Per distinguerli va letto l'esito dei run in Databricks."""

OUTCOMES = {
    "failed": "**Persist fallito**: il dispatch è arrivato, ma l'ultimo run è fallito",
    "gate_closed": (
        "**Persist non eseguito**: il dispatch è arrivato, ma il job è stato saltato dalle sue "
        "condizioni (`RMI_ORCHESTRATION_ENABLED` o branch)"
    ),
    "not_persisted": (
        "**Persistenza non eseguita**: l'ultimo run risulta riuscito, ma il job o lo step di "
        "persistenza è stato saltato o non risulta completato"
    ),
    "cancelled": "**Persist annullato**: il dispatch è arrivato, ma l'ultimo run è stato annullato",
    "stuck": "**Persist non concluso**: l'ultimo run è in coda o in corso da oltre 30 minuti",
    "other": "**Persist non riuscito**: l'ultimo run si è chiuso con un esito non previsto",
}


def describe(category, run):
    if category == "no_dispatch":
        return NO_DISPATCH
    base = category.removesuffix("_then_silent")
    text = f"{OUTCOMES[base]}: {run['html_url']} (avviato il {when(started(run))})."
    if base != category:
        text += (
            "\n\nDopo quel run non sono arrivati altri dispatch per oltre 4 ore. Da GitHub non si "
            "può sapere se i run Databricks non sono stati creati, se è fallito un task a monte o "
            "il task 14, oppure se si tratta di skip attesi (`skipped_stale_source`)."
        )
    return text


def marker(incident, since, status):
    return (
        f'<!-- rmi-persist-monitor {{"incident": {incident}, "since": "{since}", '
        f'"status": "{status}"}} -->'
    )


def issue_title(success):
    return f"Persist fermo: ultimo aggiornamento riuscito il {when(started(success))}"


def issue_body(success, category, run):
    """No elapsed time here: the text changes only when the diagnosis changes."""
    return f"""{marker(success["id"], success["run_started_at"], "open")}
@{OWNER} l'ultimo Persist riuscito risale a oltre 4 ore fa.

- Ultimo Persist riuscito: {success["html_url"]}
- Avviato il: {when(started(success))}

{describe(category, run)}

Questa issue viene aggiornata senza altre notifiche finché dura il fermo e si chiude da sola al \
primo Persist riuscito. È una segnalazione operativa automatica, non un'attività della roadmap. \
Il monitoraggio legge soltanto GitHub: non avvia, ripete o ripara nulla.
[Limiti e funzionamento]({DOC_URL})."""


def recovery_text(gap, first):
    return f"""{RECOVERY_MARKER}
**Persist ripristinato.** Primo run riuscito dopo il fermo: {first["html_url"]}, avviato il \
{when(started(first))}.

Intervallo senza Persist riusciti: {gap}. I cicli saltati non vengono recuperati."""


def find_incident(github):
    """Latest incident issue written by this monitor; anyone can open issues here, so check."""
    for issue in github.call("GET", ISSUES_PATH):
        match = MARKER.match(issue.get("body") or "")
        if match and issue["user"]["login"] == BOT and "pull_request" not in issue:
            return {
                "number": issue["number"],
                "incident": int(match[1]),
                "since": match[2],
                "recovered": match[3] == "recovered",
                "body": issue["body"].replace("\r\n", "\n").strip(),
            }
    return None


def close_incident(github, issue, first, act):
    """Comment first, then close and mark recovered: an interrupted recovery is completed later."""
    path = f"/issues/{issue['number']}"
    comments = github.call("GET", f"{path}/comments?per_page=100")
    if not any(
        c["user"]["login"] == BOT and c["body"].startswith(RECOVERY_MARKER) for c in comments
    ):
        gap = duration(started(first) - parse_time(issue["since"]))
        act("comment_recovery", "POST", f"{path}/comments", {"body": recovery_text(gap, first)})
    old = (issue["incident"], issue["since"])
    body = issue["body"].replace(marker(*old, "open"), marker(*old, "recovered"), 1)
    act("close_issue", "PATCH", path,
        {"state": "closed", "state_reason": "completed", "body": body})


def check(github, now, *, dry_run=False):
    runs = read_runs(github)
    persisted = Persisted(github)
    success = last_success(runs, persisted)
    age = now - started(success)
    issue = find_incident(github)
    actions = []

    def act(name, method, path, body):
        actions.append(name)
        if not dry_run:
            github.call(method, path, body)

    # Only a newer run that really persisted ends the incident, even if Persist stopped again since.
    ongoing = issue is not None and not issue["recovered"]
    if ongoing and started(success) > parse_time(issue["since"]):
        first = next(
            run for run in runs
            if started(run) > parse_time(issue["since"]) and persisted(run)
        )
        close_incident(github, issue, first, act)
        ongoing = False

    status, category = "ok", None
    if age > MAX_AGE:
        status = "stale"
        category, run = diagnose(runs, success, now)
        if category != "active":  # a run in progress may be about to end the stop
            body = issue_body(success, category, run)
            if not ongoing:
                act("open_issue", "POST", "/issues",
                    {"title": issue_title(success), "body": body, "assignees": [OWNER]})
            elif issue["body"] != body:
                # Editing the body sends no notification. A manually closed issue stays closed.
                act("update_issue", "PATCH", f"/issues/{issue['number']}", {"body": body})
    return {
        "status": status,
        "category": category,
        "last_success_run": success["run_number"],
        "last_success_at": success["run_started_at"],
        "age_minutes": int(age.total_seconds() // 60),
        "estimated_missed_cycles": max(0, int(age / CYCLE)) if status == "stale" else 0,
        "actions": actions,
        "dry_run": dry_run,
    }


def main(env=os.environ):
    try:
        github = GitHub(env.get("GITHUB_TOKEN", ""))
        # Anything but an explicit "false" is treated as a dry run.
        result = check(github, datetime.now(UTC), dry_run=env.get("MONITOR_DRY_RUN") != "false")
    except MonitorError as error:
        raise SystemExit(f"Persist monitor failed: {error}") from None
    except Exception as error:  # class name only, never its message
        raise SystemExit(f"Persist monitor failed: internal_{type(error).__name__}") from None
    text = json.dumps(result, sort_keys=True)
    print(text)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"### Monitoraggio Persist\n\n```json\n{text}\n```\n")


if __name__ == "__main__":
    sys.exit(main())
