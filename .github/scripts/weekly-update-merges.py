"""Merge verified bot PRs using the normal GitHub merge endpoint."""

import json
import os
import subprocess
import time
from pathlib import Path

REPOSITORIES = (
    "mcp-contabo", "mcp-schlundtech", "mcp-swetrix", "mcp-hashnode",
    "mcp-balena", "mcp-listmonk", "mcp-enhancv", "mcp-http-kit",
)
FIELDS = (
    "number,author,baseRefName,headRefName,headRefOid,isCrossRepository,isDraft,"
    "labels,mergeable,mergeStateStatus,reviewDecision,statusCheckRollup"
)
DRY_RUN = os.environ.get("DRY_RUN", "").lower() == "true"
SUCCESS = {"SUCCESS", "NEUTRAL", "SKIPPED", "EXPECTED"}
FAILURE = {"ERROR", "FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STALE"}


def github(*args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def log(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as out:
            out.write(message + "\n\n")


def kind(pr):
    if pr["baseRefName"] != "main" or pr["isCrossRepository"]:
        return None
    author = pr["author"]["login"]
    labels = {label["name"] for label in pr["labels"]}
    branch = pr["headRefName"]
    if author == "app/dependabot" and branch.startswith("dependabot/"):
        return "update"
    if author == "app/renovate" and branch.startswith("renovate/"):
        return "update"
    if (author in {"app/github-actions", "app/release-please"}
            and branch.startswith("release-please--branches--main--")
            and "autorelease: pending" in labels):
        return "release"
    return None


def readiness(pr):
    if pr["isDraft"] or pr["reviewDecision"] in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return "blocked by draft or review"
    if pr["mergeable"] == "CONFLICTING":
        return "merge conflict"
    checks = {
        check.get("conclusion") or check.get("state") or check.get("status")
        for check in pr["statusCheckRollup"] or []
    }
    if checks & FAILURE:
        return "failed checks"
    if (not checks or not checks <= SUCCESS or pr["mergeable"] != "MERGEABLE"
            or pr["mergeStateStatus"] not in {"CLEAN", "UNSTABLE", "HAS_HOOKS"}):
        return "waiting"
    return "ready"


def process(repo, phase, wait_for_release, refreshed):
    prs = github("pr", "list", "-R", repo, "--state", "open", "--limit", "500",
                 "--json", FIELDS)
    if len(prs) == 500:
        raise RuntimeError("Too many open PRs to verify the complete list")
    if phase == "release" and any(kind(pr) == "update" for pr in prs):
        return False, [f"{repo}: release deferred while update PRs are open"]
    candidates = [pr for pr in prs if kind(pr) == phase]
    if wait_for_release and not candidates:
        return False, [f"{repo}: waiting for a Release Please PR"]
    pending = []
    for pr in sorted(candidates, key=lambda entry: entry["number"]):
        endpoint = f"repos/{repo}"
        number = pr["number"]
        label = f"{repo} [#{number}](https://github.com/{repo}/pull/{number})"
        state = readiness(pr)
        if state != "ready":
            pending.append(f"{label}: {state}")
            continue
        if phase == "release":
            comparison = github("api", f"{endpoint}/compare/main...{pr['headRefOid']}",
                                "--jq", "{status}")
            if comparison["status"] != "ahead":
                key = (repo, number, pr["headRefOid"])
                if not DRY_RUN and key not in refreshed:
                    github("api", "-X", "PUT", f"{endpoint}/pulls/{number}/update-branch",
                           "-f", f"expected_head_sha={pr['headRefOid']}")
                    refreshed.add(key)
                    log(f"{label}: requested a branch update before release")
                pending.append(f"{label}: waiting for the release branch to include current main")
                continue
        if DRY_RUN:
            log(f"{label}: eligible for merge")
            continue
        settings = github("api", endpoint)
        methods = (("squash", "allow_squash_merge"), ("merge", "allow_merge_commit"),
                   ("rebase", "allow_rebase_merge"))
        method = next((name for name, setting in methods if settings.get(setting)), None)
        if method is None:
            raise RuntimeError("No merge method enabled")
        result = github("api", "-X", "PUT", f"{endpoint}/pulls/{number}/merge",
                        "-f", f"sha={pr['headRefOid']}", "-f", f"merge_method={method}")
        if not result.get("merged"):
            raise RuntimeError(f"GitHub did not merge PR #{number}")
        log(f"{label}: merged ({result['sha'][:12]})")
        # Reload before the next merge so GitHub can assess it against the new base.
        return True, pending
    return False, pending


def run_phase(phase, names, bounded_wait, updated):
    remaining = set(names)
    blocked = set()
    deadline = time.monotonic() + bounded_wait
    refreshed = set()
    while remaining:
        for repo in sorted(remaining):
            try:
                wait_for_release = (
                    phase == "release" and repo in updated and time.monotonic() - updated[repo] < 180
                )
                merged, pending = process(repo, phase, wait_for_release, refreshed)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                log(f"{repo}: {error}")
                blocked.add(repo)
                remaining.remove(repo)
                continue
            if merged:
                if phase == "update":
                    updated[repo] = time.monotonic()
                continue
            if pending and not DRY_RUN and time.monotonic() < deadline:
                continue
            for message in pending:
                log(message)
            if pending:
                blocked.add(repo)
            remaining.remove(repo)
        if remaining:
            time.sleep(20)
    return blocked


if __name__ == "__main__":
    repositories = {f"kieksme/{name}" for name in REPOSITORIES}
    updated = {}
    blocked_updates = run_phase("update", repositories, 600, updated)
    blocked_releases = run_phase("release", repositories - blocked_updates, 600, updated)
    if blocked_updates or blocked_releases:
        log("At least one repository has open PRs requiring a later run or intervention.")
        if not DRY_RUN:
            raise SystemExit(1)
