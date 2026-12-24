#!/usr/bin/env python3
"""
verify-inf-aspect-status.py — MACHINE-VERIFIED INF aspect checks.

Per ASPECT_STATUS_CONTRACT (DASH-QUALITYMATRIX-ACTIONABILITY-1):
- VERIFIED model: each aspect = objective machine check on a live signal (no self-assessment).
- 10 verified aspects eligible for the grid; content_quality + coordination are NARRATIVE
  (omitted — they are subjective, not machine-checkable).
- CI-native: every aspect live-checked via gh-api + Worker proxy (zero carry-forward,
  per the ADOPTED carry-forward fix — workspace aspects redefined to repo-state checks).

INF scope (INF-ASPECT-VERIFIER-1; supersedes the manual inf-aspect-status.json artifact):
- performance measures INF-infra latency (Worker proxy + dashboard /api/data), NOT AGG
  pipeline runtime (AGG owns that — AGG-ASPECT-PERF-OWNER-1).
- data_quality measures INF's published data-pipeline freshness (zjp-metrics.json age),
  not AGG's pool retrievable rate.

Published to data/inf-aspect-status.json (R2) by publish-inf-aspect-status.yml each cycle.
"""
import json, os, subprocess, urllib.request, datetime, sys, time

NOW = datetime.datetime.now(datetime.timezone.utc)
PROXY = "https://zjp-data-proxy.wild-queen-069e.workers.dev"
PROXY_DATA = PROXY + "/data"
DASHBOARD_API = "https://dash.zapply.jobs/api/data"

# INF-maintained pipeline repos (where INF's CI gates, configs, scripts live).
INF_REPOS = [
    "zapplyjobs/jobs-data-2026",
    "zapplyjobs/jobs-aggregator-engine",
    "zapplyjobs/job-board-processing",
]
# CI gate workflow per repo (verification + change_mgmt checks).
GATE_WORKFLOW = {
    "zapplyjobs/jobs-data-2026": "gate.yml",
    "zapplyjobs/jobs-aggregator-engine": "gate.yml",
    "zapplyjobs/job-board-processing": "ci-gate.yml",
}


def gh_json(args, attempts=3):
    for _ in range(attempts):
        try:
            out = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=30)
            if out.returncode == 0 and out.stdout.strip():
                return json.loads(out.stdout)
        except Exception:
            pass
        time.sleep(1)
    return None


def gh_runs(repo, workflow=None, limit=5, branch=None):
    args = ["run", "list", "-R", repo, "-L", str(limit), "--json", "status,conclusion,createdAt,headBranch"]
    if workflow:
        args = ["run", "list", "-R", repo, "-w", workflow, "-L", str(limit),
                "--json", "status,conclusion,createdAt,headBranch"]
    if branch:
        args.extend(["--branch", branch])
    rows = gh_json(args) or []
    return [r for r in rows if r.get("status") == "completed"]


def proxy_json(path, timeout=15):
    req = urllib.request.Request(PROXY_DATA + "/" + path, headers={"User-Agent": "verify-inf-aspect/1.0", "X-Proxy-Token": os.environ.get("DATA_PROXY_TOKEN", "")})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        print(f"[proxy_json] {path}: {e}", file=sys.stderr)
        return None


def green_if(cond):
    return "GREEN" if cond else "RED"


def gh_file_age_days(repo, filepath):
    commits = gh_json(["api", f"/repos/{repo}/commits?path={filepath}&per_page=1"]) or []
    if not commits:
        return None
    ts = commits[0].get("commit", {}).get("author", {}).get("date", "")
    if not ts:
        return None
    try:
        d = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (NOW - d).days
    except Exception:
        return None


def bucket_age(age, green_days, yellow_days):
    # INF-ASPECTPUB-AGECAP-1 re-scope (2026-09-13): evidence strings carry their OWN bar
    # so consumers cannot misread an old-by-design age as stale probe data (the AIH F68
    # 14d-cap request misread the ratified 180d structural-README bar as staleness; the
    # contract's staleness axis is generated_at freshness, covered by the 7d/30d flags).
    basis = f" (bar: GREEN<={green_days}d, YELLOW<={yellow_days}d)"
    if age is None:
        return "RED", "age unknown" + basis
    if age <= green_days:
        return "GREEN", f"{age}d ago" + basis
    if age <= yellow_days:
        return "YELLOW", f"{age}d ago" + basis
    return "RED", f"{age}d ago" + basis


def parse_iso(ts):
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


# --- CI-runnable checks (all aspects live — zero carry-forward) ---

def c_verification():
    """CI gates pass on INF pipeline repos."""
    fails, total = 0, 0
    detail = []
    for repo, wf in GATE_WORKFLOW.items():
        runs = gh_runs(repo, workflow=wf, limit=3, branch="main")
        if not runs:
            detail.append(f"{repo.split('/')[-1]}: no runs")
            fails += 1
            total += 1
            continue
        latest = runs[0]
        total += 1
        if latest.get("conclusion") != "success":
            fails += 1
        detail.append(f"{repo.split('/')[-1]}:{latest.get('conclusion')}")
    status = green_if(fails == 0)
    return status, f"gates {total - fails}/{total} green ({', '.join(detail)})", "gh-api:CI"


def c_monitoring():
    """pipeline-alert.yml exists + recently fired (INF owns pipeline alerting)."""
    runs = gh_runs("zapplyjobs/jobs-data-2026", workflow="pipeline-alert.yml", limit=3)
    wf_exists = bool(gh_json(["api", "/repos/zapplyjobs/jobs-data-2026/actions/workflows/pipeline-alert.yml"]))
    recent = False
    if runs:
        latest = parse_iso(runs[0].get("createdAt", ""))
        if latest:
            recent = (NOW - latest).total_seconds() < 2 * 3600  # fired within 2h
    status = green_if(wf_exists and recent)
    return status, f"pipeline-alert {'present' if wf_exists else 'MISSING'}, last run {'recent' if recent else 'stale/none'}", "gh-api:workflows"


# The Dependabot read's repos: the two runners, the four private code repos and the dashboard.
# The read is the successor of the lane verifier's security aspect handed over on 2026-12-23.
SECURITY_REPOS = INF_REPOS + [
    "zapplyjobs/job-board-aggregator",
    "zapplyjobs/job-board-consumer",
    "zapplyjobs/job-board-shared",
    "zapplyjobs/zjp-dashboard",
]
CRITICAL_OR_HIGH = ("critical", "high")


def security_decision(pages_by_repo):
    """Pure decision over each repo's paginated alert pages (None = the read failed or is disabled).
    GREEN only at zero critical or high alerts across every repo; a failed or disabled read is never green."""
    total_open, crit, parts, failed = 0, 0, [], []
    for repo, pages in pages_by_repo.items():
        name = repo.split("/")[-1]
        if pages is None:
            failed.append(name)
            continue
        alerts = [alert for page in pages for alert in (page or [])]
        repo_crit = sum(1 for alert in alerts if (alert.get("security_advisory") or {}).get("severity") in CRITICAL_OR_HIGH)
        total_open += len(alerts)
        crit += repo_crit
        parts.append(f"{name}:{len(alerts)}({repo_crit}c/h)")
    detail = f"{total_open} open alerts, {crit} critical/high across {len(pages_by_repo)} repos ({', '.join(parts)})"
    if failed:
        return "YELLOW", f"{detail} | UNVERIFIED (read failed or disabled, not counted as clean): {', '.join(failed)}"
    return green_if(crit == 0), detail


def c_security():
    """No critical/high Dependabot alerts across the seven repos this lane reads, every page read.
    The where is a responder's first question, so the evidence carries each repo's count."""
    pages_by_repo = {}
    for repo in SECURITY_REPOS:
        pages_by_repo[repo] = gh_json(["api", f"/repos/{repo}/dependabot/alerts?state=open&per_page=100", "--paginate", "--slurp"])
    status, detail = security_decision(pages_by_repo)
    return status, detail, "gh-api:dependabot"


def c_data_quality():
    """INF published-data freshness — zjp-metrics.json generated recently (INF's data pipeline)."""
    m = proxy_json("zjp-metrics.json")
    gen = parse_iso((m or {}).get("generated_at", "")) if m else None
    if not gen:
        return "RED", "zjp-metrics.json generated_at missing/unreachable", "proxy:zjp-metrics"
    age_min = (NOW - gen).total_seconds() / 60
    if age_min < 30:
        return "GREEN", f"zjp-metrics.json {int(age_min)}m old", "proxy:zjp-metrics"
    if age_min < 120:
        return "YELLOW", f"zjp-metrics.json {int(age_min)}m old (>30m)", "proxy:zjp-metrics"
    return "RED", f"zjp-metrics.json {int(age_min)}m old (>120m)", "proxy:zjp-metrics"


def c_performance():
    """INF-infra latency — Worker proxy + dashboard /api/data response time.
    Correctly scoped to INF infrastructure (NOT AGG pipeline runtime)."""
    def timed_get(url, timeout=8):
        req = urllib.request.Request(url, headers={"User-Agent": "verify-inf-aspect/1.0", "X-Proxy-Token": os.environ.get("DATA_PROXY_TOKEN", "")})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                r.read()
            return time.time() - t0
        except Exception:
            return None
    proxy_t = timed_get(PROXY_DATA + "/zjp-metrics.json")
    dash_t = timed_get(DASHBOARD_API)
    if proxy_t is None or dash_t is None:
        return "RED", f"unreachable (proxy={'ok' if proxy_t is not None else 'fail'}, dash={'ok' if dash_t is not None else 'fail'})", "proxy+dashboard:latency"
    worst = max(proxy_t, dash_t)
    if worst < 3.0:
        return "GREEN", f"proxy {proxy_t:.2f}s, dashboard /api/data {dash_t:.2f}s", "proxy+dashboard:latency"
    if worst < 8.0:
        return "YELLOW", f"proxy {proxy_t:.2f}s, dashboard /api/data {dash_t:.2f}s (>3s)", "proxy+dashboard:latency"
    return "RED", f"proxy {proxy_t:.2f}s, dashboard /api/data {dash_t:.2f}s (>8s)", "proxy+dashboard:latency"


def c_infrastructure():
    """Deploy health — Worker proxy returns 200 + valid JSON (R2 data path live)."""
    m = proxy_json("zjp-metrics.json")
    if m and isinstance(m, dict) and len(m) > 5:
        return "GREEN", f"Worker proxy 200 + valid JSON ({len(m)} keys); R2 data path live", "proxy:health"
    return "RED", "Worker proxy not returning valid data", "proxy:health"


def c_configuration():
    """INF config freshness — workflow files on pipeline repos not stale (neglect proxy)."""
    ages = []
    for repo in INF_REPOS:
        age = gh_file_age_days(repo, ".github/workflows")
        if age is not None:
            ages.append(age)
    if not ages:
        return "RED", "workflow dir age unknown", "gh-api:commits"
    return bucket_age(max(ages), 60, 180) + ("gh-api:commits",)


def c_discoverability():
    """README freshness on the main pipeline repo (repo-resident discoverability proxy).
    180-day GREEN threshold: an infrastructure repo README is structural, not dynamic —
    a stable 2-line README that accurately describes the repo shouldn't be YELLOW at 90d.
    Raised from 90→180 (INF-DISCOVERABILITY-STALE-EVIDENCE-1)."""
    age = gh_file_age_days("zapplyjobs/jobs-data-2026", "README.md")
    return bucket_age(age, 180, 365) + ("gh-api:commits",)


def c_documentation():
    """Recent commit activity on INF pipeline scripts (documentation-freshness proxy)."""
    age = gh_file_age_days("zapplyjobs/jobs-data-2026", ".github/scripts")
    return bucket_age(age, 30, 90) + ("gh-api:commits",)


def c_change_mgmt():
    """CI gate auto-triggers on push (SDLC enforcement proxy, non-redundant with verification)."""
    content = gh_json(["api", "/repos/zapplyjobs/jobs-data-2026/contents/.github/workflows/gate.yml"])
    if not content:
        return "RED", "gate.yml not found", "gh-api:repo-contents"
    import base64
    body = base64.b64decode(content.get("content", "") or "").decode(errors="replace")
    has_push = "push:" in body or "'push'" in body or '"push"' in body
    return green_if(has_push), f"gate.yml {'auto-triggers on push' if has_push else 'manual-only'} — enforcement proxy", "gh-api:repo-contents"


CI_CHECKS = {
    "verification": c_verification,
    "monitoring": c_monitoring,
    "data_quality": c_data_quality,
    "performance": c_performance,
    "infrastructure": c_infrastructure,
    "configuration": c_configuration,
    "discoverability": c_discoverability,
    "documentation": c_documentation,
    "security": c_security,
    "change_mgmt": c_change_mgmt,
}


def verify():
    aspects = {}
    for name, fn in CI_CHECKS.items():
        try:
            result = fn()
            # normalize: function returns (status, evidence[, source])
            status = result[0]
            evidence = result[1]
            source = result[2] if len(result) > 2 else "gh-api"
            aspects[name] = {"status": status, "evidence": evidence, "source": source}
        except Exception as e:
            aspects[name] = {"status": "RED", "evidence": f"check error: {e}", "source": "error"}
    return {"module": "INF", "generated_at": NOW.isoformat(), "aspects": aspects}


def publish_r2(data_str):
    """R2-PRIMARY: publish inf-aspect-status.json to R2 (canonical object store).
    Uses boto3 (proper SigV4). Reads R2_* env."""
    import os, boto3
    s3 = boto3.client("s3", region_name="auto",
                      endpoint_url=os.environ["R2_ENDPOINT"],
                      aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                      aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
    s3.put_object(Bucket=os.environ["R2_BUCKET_NAME"],
                  Key="data/inf-aspect-status.json",
                  Body=data_str.encode(), ContentType="application/json")
    print("published R2: data/inf-aspect-status.json", file=sys.stderr)


if __name__ == "__main__":
    result = verify()
    data_str = json.dumps(result, indent=2)

    do_publish = "--publish" in sys.argv
    if do_publish:
        try:
            publish_r2(data_str)
        except Exception as e:
            print(f"R2 publish FAILED: {e}", file=sys.stderr)

    sys.stdout.write(data_str)
    counts = {}
    for v in result["aspects"].values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    print(f"\nINF Aspect Status Summary: {counts}", file=sys.stderr)
