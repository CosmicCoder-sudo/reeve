"""PR acceptance: a card's «done» is proven by GitHub, not by prose.

A card declares a completion contract in its body — `ACCEPT=owner/repo`
(a PR is expected), `ACCEPT=<full PR url>` (this exact PR), or
`ACCEPT=local-only` (no gate). Closing a card with a PR contract runs
an acceptance check: the PR must be open or merged, and every required
CI check must conclude `success` on the CURRENT head commit. Anything
else — pending, failing, stale head, unreadable evidence — refuses the
completion honestly: the card stays in flight and the worker retries.

The transport (the `gh` CLI) sits behind one seam — an `api(command)`
callable — so the decision matrix is pure and testable offline. The
engine never trusts the worker's claim: it re-fetches the evidence
itself and records the receipt on the card's event log.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Callable

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)$")
_PR_SEARCH_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
_CONTRACT_RE = re.compile(r"ACCEPT=(\S+)", re.IGNORECASE)


def parse_contract(body: str) -> tuple[str, str] | None:
    """The completion contract from the card body: (kind, value).

    kind: "local-only" | "repo" | "pr". None when the card declares none.
    A malformed ACCEPT value raises — a silent unenforced contract is the
    failure mode this marker exists to prevent.
    """
    match = _CONTRACT_RE.search(body or "")
    if match is None:
        return None
    value = match.group(1)
    if value == "local-only":
        return ("local-only", value)
    if _PR_RE.match(value):
        return ("pr", value)
    if _REPO_RE.match(value):
        return ("repo", value)
    raise ValueError(
        f"Метка ACCEPT= есть, но контракт не распознан («{value}»): ждётся "
        "ACCEPT=local-only, ACCEPT=owner/repo или ACCEPT=<полный URL PR>."
    )


def classify_check(check: dict[str, Any], head_sha: str) -> str:
    """One check's receipt class against the CURRENT head: stale | pending
    | success | failure | infra. Old-head successes never transfer."""
    if check.get("head_sha") != head_sha:
        return "stale"
    status = check.get("status")
    if status is not None and status != "completed":
        return "pending"
    conclusion = check.get("conclusion")
    if conclusion == "success":
        return "success"
    if conclusion in ("failure",):
        return "failure"
    return "infra"


def collect_acceptance(
    pr_url: str,
    *,
    required: list[str],
    api: Callable[[list[str]], Any],
) -> dict[str, Any]:
    """Fetch the evidence and judge; returns a receipt, never raises for
    a bad verdict — raising is for transport faults only (the caller
    turns those into an honest refusal too).

    The receipt: {ok, classification, detail, checks: [{name, class}]}.
    """
    match = _PR_RE.match(pr_url)
    if match is None:
        raise ValueError(f"«{pr_url}» — не полный URL PR на github.com.")
    repo, number = match.group(1), match.group(2)
    pull = api(["repos", repo, "pulls", number])
    state = str(pull.get("state", ""))
    merged = bool(pull.get("merged"))
    if state == "closed" and not merged:
        return {"ok": False, "classification": "stale", "detail": "PR закрыт без слияния", "checks": []}
    sha = str(pull.get("head", {}).get("sha", ""))
    if not sha:
        return {"ok": False, "classification": "infra", "detail": "у PR нет head-коммита", "checks": []}

    runs_response = api(["repos", repo, "commits", sha, "check-runs"])
    runs = runs_response.get("check_runs", []) if isinstance(runs_response, dict) else runs_response
    statuses = api(["repos", repo, "commits", sha, "statuses"])
    if not isinstance(statuses, list):
        statuses = []

    receipts: dict[str, dict[str, Any]] = {}
    for run in runs or []:
        name = str(run.get("name", ""))
        if name in required and name not in receipts:
            receipts[name] = {
                "name": name,
                "class": classify_check(run, sha),
                "url": run.get("html_url", ""),
            }
    for status in statuses:
        name = str(status.get("context", ""))
        if name in required and name not in receipts:
            adapted = {
                "name": name,
                "head_sha": status.get("sha"),
                "status": "completed" if status.get("state") in ("success", "failure", "error") else "pending",
                "conclusion": "success" if status.get("state") == "success" else status.get("state"),
            }
            receipts[name] = {
                "name": name,
                "class": classify_check(adapted, sha),
                "url": status.get("target_url", ""),
            }

    check_lines: list[dict[str, str]] = sorted(receipts.values(), key=lambda item: item["name"])
    missing = [name for name in required if name not in receipts]
    if missing:
        return {
            "ok": False,
            "classification": "missing",
            "detail": "нет обязательных проверок на текущем head: " + ", ".join(missing),
            "checks": check_lines,
        }
    bad = [item for item in check_lines if item["class"] != "success"]
    if bad:
        worst = next(
            (item for item in bad if item["class"] == "failure"),
            bad[0],
        )
        return {
            "ok": False,
            "classification": worst["class"],
            "detail": "; ".join(f"{item['name']}: {item['class']}" for item in bad),
            "checks": check_lines,
        }
    return {
        "ok": True,
        "classification": "success",
        "detail": f"PR {state}, head {sha[:8]}",
        "checks": check_lines,
    }


def make_gh_runner(required: list[str]) -> Callable[[dict[str, str]], dict[str, Any]]:
    """The gh-CLI transport seam: fetch → judge, wrapped for the store.

    Returned callable takes {pr_url} and returns the receipt; transport
    faults (no gh, no login, timeouts) surface as BoardError-shaped
    ValueErrors with honest text.
    """

    def api(endpoint_parts: list[str]) -> Any:
        command = ["gh", "api", "/".join(["repos"] + endpoint_parts[1:]) if endpoint_parts[0] == "repos" else "/".join(endpoint_parts)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"gh не выполнился: {exc.__class__.__name__}") from exc
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()[:200]
            raise ValueError(f"gh вернул ошибку ({result.returncode}): {stderr}")
        import json

        return json.loads(result.stdout)

    def run(arguments: dict[str, str]) -> dict[str, Any]:
        return collect_acceptance(arguments["pr_url"], required=list(required), api=api)

    return run


def resolve_pr_url(contract_kind: str, contract_value: str, summary: str) -> str | None:
    """The PR the completion claims: from the contract (exact PR) or from
    a PR URL anywhere in the summary (repo contract). None when none is cited."""
    if contract_kind == "pr":
        return contract_value
    match = _PR_SEARCH_RE.search(summary or "")
    return match.group(0) if match else None
