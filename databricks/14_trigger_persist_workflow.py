# Databricks notebook source
# MAGIC %md
# MAGIC # 14 - Trigger the existing GitHub Persist workflow after a fully successful refresh
# MAGIC Runs only when ALL upstream tasks succeeded (`run_if: ALL_SUCCESS`).
# MAGIC One dispatch, no retry, no polling. Reads and writes no tables.
# MAGIC The token comes from a secret scope and is never printed.

# COMMAND ----------

import json
import re
import urllib.error
import urllib.request

REPO = "matteocavo/rome-mobility-intelligence"
WORKFLOW_FILE = "persist-current-predictions.yml"
REF = "main"
API_HOST = "api.github.com"
SECRET_SCOPE = "rmi_github"
SECRET_KEY = "persist_dispatch_token"
TIMEOUT_SECONDS = 20


class DispatchError(RuntimeError):
    """Message carries only a fixed category and an HTTP status; never a body, URL or token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def build_request(token, source_run_id):
    if not re.fullmatch(r"[0-9]{1,20}", str(source_run_id)):
        raise DispatchError("invalid_source_run_id")
    if not isinstance(token, str) or not token.strip():
        raise DispatchError("missing_token")
    url = f"https://{API_HOST}/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    body = json.dumps({"ref": REF, "inputs": {"source_run_id": str(source_run_id)}}).encode()
    return urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "rmi-refresh-orchestrator",
        },
    )


def dispatch(token, source_run_id, opener=None):
    """Exactly one POST. 204 is the only success. No retry: a failed dispatch must stay visible."""
    request = build_request(token, source_run_id)
    # Default handlers (incl. environment proxies) as in the egress probe; only redirects are blocked.
    opener = opener or urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        raise DispatchError(f"github_http_{int(error.code)}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DispatchError("egress_or_network_error") from None
    if status != 204:
        raise DispatchError(f"unexpected_status_{int(status)}")
    return {"status": 204, "repo": REPO, "workflow": WORKFLOW_FILE, "ref": REF,
            "source_run_id": str(source_run_id)}

# COMMAND ----------

_dbutils = globals().get("dbutils")  # absent in the offline tests
if _dbutils is not None:
    _dbutils.widgets.text("source_run_id", "")
    _token = _dbutils.secrets.get(SECRET_SCOPE, SECRET_KEY)
    print(json.dumps(dispatch(_token, _dbutils.widgets.get("source_run_id"))))
