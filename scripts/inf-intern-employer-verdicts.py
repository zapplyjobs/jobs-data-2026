#!/usr/bin/env python3
"""inf-intern-employer-verdicts.py — Employer-side liveness verdicts for DB-inactive served internships.

Owner: INF
Row: INF-INTERN-EMPLOYER-VERDICTS-1 (consumer: OUT-INTERN-GATE-BUILD-1)
Ruling: projects/zjp/RULINGS.md (2026-12-03) — check the employer first; hide only
internships confirmed closed; leave unknown rows listed.

Reads pre-gate R2 `data/all_jobs.json` (using the exact US+tech+120d internship scope
from `produce-sjd-jobs.js`, avoiding the post-gate `sjd-jobs.json` feedback loop where
already-dropped closed internships would disappear and flap on the next cycle), joins
against Supabase `jobs` for `is_active = false`, checks each flagged internship at its
employer using conservative ATS-specific verifiers (Workday via wd-fetch-proxy with
per-tenant + global pacing and 429 retry, Greenhouse boards-api with custom-domain
board validation, Oracle CXS REST, Ashby non-user GraphQL, Lever postings API,
SmartRecruiters postings API, Phenom 410), and publishes `data/intern-employer-verdicts.json` to R2.

Env (sourced from ~/.secrets/r2-zjp.env, ~/.secrets/supabase-zjp.env, ~/.secrets/zjp.env):
  R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
  DATA_PROXY_TOKEN  (required for Workday via wd-fetch-proxy)

Usage:
  python3 projects/zjp/scripts/inf-intern-employer-verdicts.py --self-test
  python3 projects/zjp/scripts/inf-intern-employer-verdicts.py --dry-run --limit 30
  python3 projects/zjp/scripts/inf-intern-employer-verdicts.py --publish --out /tmp/verdicts.json
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

WD_PROXY_BASE = "https://wd-fetch-proxy.wild-queen-069e.workers.dev/?url="
UA_BOT = "Mozilla/5.0 (compatible; job-board-bot/1.0)"
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
DEFAULT_POOL_KEY = "data/all_jobs.json"
DEFAULT_OUT_KEY = "data/intern-employer-verdicts.json"
# The sjd artifact's technology domains (produce-sjd-jobs.js reads the published definition,
# RULINGS.md 2026-12-15 SUP). A literal here so this scope matches the producer's exactly; INF's
# drift check (inf-tech-definition-drift.py) lists it and names the day the definition moves.
# Until 2026-12-30 it carried product and not IT (OUT-AUDIT-SCOPE-1 D-2, operator word 2026-12-29).
SJD_TECH_DOMAINS = frozenset({"software", "data_science", "ai", "hardware", "it"})
SJD_INTERNSHIP_WINDOW_SECS = 120 * 24 * 60 * 60

WD_URL_RE = re.compile(r"^https?://([\w-]+\.wd\d+\.myworkdayjobs\.com)/(.*)$")
GH_URL_RE = re.compile(r"greenhouse\.io/([^/]+)/jobs/(\d+)")
GH_ID_RE = re.compile(r"^greenhouse-(.+)-(\d+)$")
ORACLE_URL_RE = re.compile(r"^(https?://[^/]+)/.*?/sites/([^/]+)/job/([^/?_]+)")
ASHBY_URL_RE = re.compile(r"jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{36})")
LEVER_URL_RE = re.compile(r"jobs\.lever\.co/([^/]+)/([0-9a-f-]{36})")
SR_URL_RE = re.compile(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def http_request(
    url: str,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 20,
    max_bytes: int = 131072,
) -> tuple[int | None, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read(max_bytes)
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        try:
            body = e.read(16384)
        except Exception:
            body = b""
        return e.code, hdrs, body
    except Exception as e:
        return None, {}, str(e).encode("utf-8", "replace")


def parse_workday_url(url: str) -> tuple[str, str, str, str] | None:
    m = WD_URL_RE.match(url or "")
    if not m:
        return None
    host = m.group(1).lower()
    path = m.group(2).split("?", 1)[0].split("#", 1)[0]
    segs = [s for s in path.split("/") if s]
    if "job" not in segs:
        return None
    jidx = segs.index("job")
    if jidx < 1:
        return None
    tenant = host.split(".", 1)[0]
    site = segs[jidx - 1]
    ext = "/" + "/".join(segs[jidx:])
    return host, tenant, site, ext


def parse_greenhouse(source_id: str, url: str) -> tuple[str, str, bool] | None:
    """Return (board_slug, job_id, is_direct_gh_url)."""
    m = GH_URL_RE.search(url or "")
    if m:
        return m.group(1), m.group(2), True
    m2 = GH_ID_RE.match(source_id or "")
    if m2:
        return m2.group(1), m2.group(2), False
    return None


def parse_oracle(url: str) -> tuple[str, str, str] | None:
    m = ORACLE_URL_RE.match(url or "")
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3)


def parse_ashby(url: str) -> tuple[str, str] | None:
    m = ASHBY_URL_RE.search(url or "")
    if not m:
        return None
    return m.group(1), m.group(2)


def parse_lever(url: str) -> tuple[str, str] | None:
    m = LEVER_URL_RE.search(url or "")
    if not m:
        return None
    return m.group(1), m.group(2)


def parse_smartrecruiters(url: str) -> tuple[str, str] | None:
    m = SR_URL_RE.search(url or "")
    if not m:
        return None
    return m.group(1), m.group(2)


def detect_family(source_id: str, url: str) -> str:
    sid = (source_id or "").lower()
    host = urllib.parse.urlparse(url or "").netloc.lower()
    if "myworkdayjobs.com" in host or sid.startswith("workday-"):
        return "workday"
    if "greenhouse.io" in host or sid.startswith("greenhouse-"):
        return "greenhouse"
    if "oraclecloud.com" in host or sid.startswith("oracle-"):
        return "oracle"
    if "ashbyhq.com" in host or sid.startswith("ashby-"):
        return "ashby"
    if "lever.co" in host or sid.startswith("lever-"):
        return "lever"
    if "smartrecruiters.com" in host or sid.startswith("sr-"):
        return "smartrecruiters"
    if sid.startswith("phenom-"):
        return "phenom"
    prefix = sid.split("-", 1)[0] if "-" in sid else "other"
    return f"other:{prefix}"


def classify_workday_response(
    status: int | None,
    headers: dict[str, str],
    body: bytes,
    today: dt.date | None = None,
) -> tuple[str, str, bool]:
    """Return (verdict, reason, retryable_429). Conservative: never false-closed."""
    today = today or dt.date.today()
    if status == 429:
        src = "wd" if headers.get("x-proxy-status") else "proxy"
        return "unknown", f"cxs 429 ({src})", True
    if status is None:
        return "unknown", f"network error: {body.decode('utf-8', 'ignore')[:80]}", False
    try:
        payload = json.loads(body.decode("utf-8", "ignore")) if body else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if status == 200 and isinstance(payload.get("jobPostingInfo"), dict):
        info = payload["jobPostingInfo"]
        end = info.get("endDate")
        if end:
            try:
                if dt.date.fromisoformat(str(end)[:10]) < today:
                    return "closed", f"cxs endDate past ({end})", False
            except ValueError:
                pass
        if info.get("posted") is False or info.get("canApply") is False:
            return "closed", f"cxs posted={info.get('posted')} canApply={info.get('canApply')}", False
        return "alive", f"cxs posted={info.get('posted')} canApply={info.get('canApply')}", False

    err_code = payload.get("errorCode")
    if status == 404 and err_code == "S21":
        return "closed", "cxs S21 not-found", False
    if status == 403 and err_code == "S22":
        return "closed", "cxs S22 permission-denied (closed req)", False
    return "unknown", f"cxs {status} {err_code or 'no-postingInfo'}".strip(), False


def classify_greenhouse_response(
    status: int | None,
    body: bytes,
    board_verified: bool,
    today: dt.date | None = None,
) -> tuple[str, str]:
    today = today or dt.date.today()
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
        except Exception:
            return "unknown", "boards-api 200 invalid json"
        if isinstance(payload, dict) and payload.get("title"):
            dl = payload.get("application_deadline")
            if dl:
                try:
                    if dt.date.fromisoformat(str(dl)[:10]) < today:
                        return "closed", f"boards-api application_deadline past ({dl})"
                except ValueError:
                    pass
            return "alive", "boards-api title present"
        return "unknown", "boards-api 200 no title"
    if status == 404:
        if board_verified:
            return "closed", "boards-api job 404 (board verified)"
        return "unknown", "boards-api 404 (custom-domain board unverified)"
    return "unknown", f"boards-api {status}"


def classify_oracle_response(status: int | None, body: bytes) -> tuple[str, str]:
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
        except Exception:
            return "unknown", "oracle api 200 invalid json"
        if isinstance(payload, dict):
            items = payload.get("items")
            if isinstance(items, list) and len(items) > 0:
                return "alive", "oracle requisition items populated"
            if payload.get("count") == 0 and isinstance(items, list) and len(items) == 0:
                return "closed", "oracle requisition count=0"
    return "unknown", f"oracle api {status}"


def classify_ashby_response(status: int | None, body: bytes) -> tuple[str, str]:
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
        except Exception:
            return "unknown", "ashby gql 200 invalid json"
        if not isinstance(payload, dict) or payload.get("errors"):
            return "unknown", "ashby gql error"
        data = payload.get("data")
        if isinstance(data, dict) and "jobPosting" in data:
            jp = data["jobPosting"]
            if jp is None:
                return "closed", "ashby gql jobPosting=null"
            if isinstance(jp, dict):
                if jp.get("isListed") is True:
                    return "alive", "ashby gql isListed=true"
                return "unknown", f"ashby gql isListed={jp.get('isListed')}"
    return "unknown", f"ashby gql {status}"


def classify_lever_response(status: int | None, body: bytes) -> tuple[str, str]:
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
            if isinstance(payload, dict) and payload.get("id"):
                return "alive", "lever postings api 200"
        except Exception:
            pass
        return "unknown", "lever postings api 200 invalid json"
    if status == 404:
        return "closed", "lever postings api 404"
    return "unknown", f"lever postings api {status}"


def classify_smartrecruiters_response(status: int | None, body: bytes) -> tuple[str, str]:
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
            if isinstance(payload, dict) and payload.get("id"):
                return "alive", "sr postings api 200"
        except Exception:
            pass
        return "unknown", "sr postings api 200 invalid json"
    if status == 404:
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
            if isinstance(payload, dict) and payload.get("code") == "RESOURCE_NOT_FOUND":
                return "closed", "sr postings api 404 RESOURCE_NOT_FOUND"
        except Exception:
            pass
        return "closed", "sr postings api 404"
    return "unknown", f"sr postings api {status}"


def classify_phenom_response(status: int | None, body: bytes) -> tuple[str, str]:
    if status == 410:
        return "closed", "phenom page 410 Gone"
    if status == 200:
        head = body[:32768].decode("utf-8", "ignore")
        if re.search(r"this job is no longer available|job has been filled|position has been closed", head, re.I):
            return "closed", "phenom page declares closed"
        return "alive", "phenom page 200"
    return "unknown", f"phenom page {status}"


def round_robin_by_tenant(items: list[dict[str, Any]], key_fn: Callable[[dict[str, Any]], str]) -> list[dict[str, Any]]:
    """Interleave items across tenants (largest tenant first) to maximize per-tenant spacing."""
    buckets: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    for item in items:
        buckets[key_fn(item)].append(item)
    order = sorted(buckets.keys(), key=lambda k: (-len(buckets[k]), k))
    out: list[dict[str, Any]] = []
    active = deque(order)
    while active:
        t = active.popleft()
        out.append(buckets[t].popleft())
        if buckets[t]:
            active.append(t)
    return out


class Verifier:
    def __init__(
        self,
        proxy_token: str,
        wd_global_gap: float = 0.35,
        wd_tenant_gap: float = 3.0,
        wd_max_retries: int = 2,
        wd_429_backoff: float = 15.0,
        other_host_gap: float = 0.25,
        requester: Callable[..., tuple[int | None, dict[str, str], bytes]] = http_request,
    ) -> None:
        self.proxy_token = proxy_token
        self.wd_global_gap = wd_global_gap
        self.wd_tenant_gap = wd_tenant_gap
        self.wd_max_retries = wd_max_retries
        self.wd_429_backoff = wd_429_backoff
        self.other_host_gap = other_host_gap
        self.requester = requester
        self._gh_board_ok: dict[str, bool] = {}
        self._gh_lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._host_last: dict[str, float] = {}
        self._host_meta_lock = threading.Lock()

    def _pace_host(self, host: str, gap: float) -> None:
        with self._host_meta_lock:
            lock = self._host_locks[host]
        with lock:
            now = time.monotonic()
            last = self._host_last.get(host, 0.0)
            wait = gap - (now - last)
            if wait > 0:
                time.sleep(wait)
            self._host_last[host] = time.monotonic()

    def _verify_gh_board(self, slug: str) -> bool:
        with self._gh_lock:
            if slug in self._gh_board_ok:
                return self._gh_board_ok[slug]
        self._pace_host("boards-api.greenhouse.io", self.other_host_gap)
        st, _, _ = self.requester(
            f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug, safe='')}",
            headers={"Accept": "application/json", "User-Agent": UA_BROWSER},
            timeout=15,
        )
        ok = st == 200
        with self._gh_lock:
            self._gh_board_ok[slug] = ok
        return ok

    def check_non_workday(self, item: dict[str, Any]) -> dict[str, Any]:
        sid = item["source_id"]
        url = item["url"]
        fam = item["family"]

        if fam == "greenhouse":
            parsed = parse_greenhouse(sid, url)
            if not parsed:
                return self._rec(fam, "unknown", "greenhouse url/id unmatched", None)
            slug, jid, is_direct = parsed
            self._pace_host("boards-api.greenhouse.io", self.other_host_gap)
            st, _, body = self.requester(
                f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug, safe='')}/jobs/{jid}",
                headers={"Accept": "application/json", "User-Agent": UA_BROWSER},
                timeout=15,
            )
            board_ok = True if is_direct else (True if st == 200 else self._verify_gh_board(slug))
            verdict, reason = classify_greenhouse_response(st, body, board_ok)
            return self._rec(fam, verdict, reason, st)

        if fam == "oracle":
            parsed = parse_oracle(url)
            if not parsed:
                return self._rec(fam, "unknown", "oracle url unmatched", None)
            base, site, req_id = parsed
            host = urllib.parse.urlparse(base).netloc.lower()
            self._pace_host(host, 0.5)
            api = (
                f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                f"?expand=all&onlyData=true&finder=ById%3BId%3D%22{urllib.parse.quote(req_id, safe='')}%22%2CsiteNumber%3D{urllib.parse.quote(site, safe='')}"
            )
            st, _, body = self.requester(api, headers={"Accept": "application/json", "User-Agent": UA_BROWSER}, timeout=20)
            verdict, reason = classify_oracle_response(st, body)
            return self._rec(fam, verdict, reason, st)

        if fam == "ashby":
            parsed = parse_ashby(url)
            if not parsed:
                return self._rec(fam, "unknown", "ashby url unmatched", None)
            slug, jid = parsed
            self._pace_host("jobs.ashbyhq.com", self.other_host_gap)
            gql = json.dumps({
                "operationName": "ApiJobPosting",
                "variables": {"organizationHostedJobsPageName": slug, "jobPostingId": jid},
                "query": "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) { id title isListed } }",
            }).encode("utf-8")
            st, _, body = self.requester(
                "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting",
                headers={"Content-Type": "application/json", "User-Agent": UA_BROWSER},
                data=gql,
                timeout=15,
            )
            verdict, reason = classify_ashby_response(st, body)
            return self._rec(fam, verdict, reason, st)

        if fam == "lever":
            parsed = parse_lever(url)
            if not parsed:
                return self._rec(fam, "unknown", "lever url unmatched", None)
            slug, jid = parsed
            self._pace_host("api.lever.co", self.other_host_gap)
            st, _, body = self.requester(
                f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug, safe='')}/{jid}?mode=json",
                headers={"Accept": "application/json", "User-Agent": UA_BROWSER},
                timeout=15,
            )
            verdict, reason = classify_lever_response(st, body)
            return self._rec(fam, verdict, reason, st)

        if fam == "smartrecruiters":
            parsed = parse_smartrecruiters(url)
            if not parsed:
                return self._rec(fam, "unknown", "sr url unmatched", None)
            company, jid = parsed
            self._pace_host("api.smartrecruiters.com", self.other_host_gap)
            st, _, body = self.requester(
                f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(company, safe='')}/postings/{jid}",
                headers={"Accept": "application/json", "User-Agent": UA_BROWSER},
                timeout=15,
            )
            verdict, reason = classify_smartrecruiters_response(st, body)
            return self._rec(fam, verdict, reason, st)

        if fam == "phenom":
            host = urllib.parse.urlparse(url).netloc.lower() or "phenom"
            self._pace_host(host, 0.5)
            st, _, body = self.requester(url, headers={"User-Agent": UA_BROWSER}, timeout=20)
            verdict, reason = classify_phenom_response(st, body)
            return self._rec(fam, verdict, reason, st)

        return self._rec(fam, "unknown", f"unsupported family ({fam}); left listed per ruling", None)

    def check_workday_batch(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        if not items:
            return results
        if not self.proxy_token:
            for item in items:
                results[item["source_id"]] = self._rec("workday", "unknown", "missing DATA_PROXY_TOKEN", None)
            return results

        parsed_items: list[dict[str, Any]] = []
        for item in items:
            parsed = parse_workday_url(item["url"])
            if not parsed:
                results[item["source_id"]] = self._rec("workday", "unknown", "workday url shape unmatched", None)
                continue
            host, tenant, site, ext = parsed
            cxs = f"https://{host}/wday/cxs/{tenant}/{site}{ext}"
            parsed_items.append({**item, "_host": host, "_cxs": cxs, "_attempts": 0})

        queue = deque(round_robin_by_tenant(parsed_items, lambda x: x["_host"]))
        tenant_next_ok: dict[str, float] = {}
        global_next_ok = 0.0
        global_gap = self.wd_global_gap
        proxy_429s = 0
        wd_429s = 0

        while queue:
            item = queue.popleft()
            host = item["_host"]
            now = time.monotonic()
            ready_at = max(global_next_ok, tenant_next_ok.get(host, 0.0))
            if ready_at > now:
                if len(queue) > 0 and (ready_at - now) > 1.0:
                    soonest = min((max(global_next_ok, tenant_next_ok.get(x["_host"], 0.0)) for x in queue), default=ready_at)
                    if soonest + 0.25 < ready_at:
                        queue.append(item)
                        if soonest > now:
                            time.sleep(min(soonest - now, 0.5))
                        continue
                time.sleep(ready_at - now)

            purl = WD_PROXY_BASE + urllib.parse.quote(item["_cxs"], safe="")
            st, hdrs, body = self.requester(
                purl,
                headers={
                    "User-Agent": UA_BOT,
                    "Accept": "application/json",
                    "X-Proxy-Token": self.proxy_token,
                },
                timeout=20,
            )
            now_after = time.monotonic()
            global_next_ok = now_after + global_gap
            tenant_next_ok[host] = now_after + self.wd_tenant_gap

            verdict, reason, retryable = classify_workday_response(st, hdrs, body)
            if retryable:
                item["_attempts"] += 1
                is_proxy = not bool(hdrs.get("x-proxy-status"))
                retry_after = 10.0 if self.wd_429_backoff > 0 else 0.0
                if hdrs.get("retry-after"):
                    try:
                        retry_after = max(0.0, min(30.0, float(hdrs["retry-after"])))
                    except ValueError:
                        pass
                if is_proxy:
                    proxy_429s += 1
                    global_gap = min(1.5, global_gap + 0.15)
                    global_next_ok = now_after + max(self.wd_429_backoff, retry_after)
                else:
                    wd_429s += 1
                    tenant_next_ok[host] = now_after + max(self.wd_429_backoff, retry_after)
                if item["_attempts"] <= self.wd_max_retries:
                    queue.append(item)
                    continue
                reason = f"{reason} after {item['_attempts']} attempts"

            results[item["source_id"]] = self._rec("workday", verdict, reason, st)

        if proxy_429s or wd_429s:
            print(f"  workday 429 summary: proxy_429={proxy_429s}, wd_api_429={wd_429s}", file=sys.stderr)
        return results

    @staticmethod
    def _rec(family: str, verdict: str, reason: str, status: int | None) -> dict[str, Any]:
        return {
            "verdict": verdict,
            "family": family,
            "checked_at": utc_now_iso(),
            "reason": reason,
            "http_status": status,
        }


def _parse_posted_at_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def is_sjd_scoped_internship(row: dict[str, Any], now_utc: dt.datetime | None = None) -> bool:
    """Match produce-sjd-jobs.js mapRow() pre-gate internship scope exactly."""
    if not row.get("id"):
        return False
    tags = row.get("tags")
    if not isinstance(tags, dict):
        return False
    locs = tags.get("locations")
    if not isinstance(locs, list) or "us" not in locs:
        return False
    domains = tags.get("domains")
    if not isinstance(domains, list) or not any(d in SJD_TECH_DOMAINS for d in domains):
        return False
    if (tags.get("employment") or "") != "internship":
        return False
    posted = row.get("posted_at")
    if posted:
        posted_dt = _parse_posted_at_utc(posted)
        if posted_dt is not None:
            now = now_utc or dt.datetime.now(dt.timezone.utc)
            if (now - posted_dt).total_seconds() >= SJD_INTERNSHIP_WINDOW_SECS:
                return False
    return True


def load_prior_closed_ids(s3: Any, bucket: str, r2_key: str) -> set[str]:
    """Read previously confirmed-closed IDs from existing verdict artifact (best-effort)."""
    try:
        raw = s3.get_object(Bucket=bucket, Key=r2_key)["Body"].read()
        doc = json.loads(raw)
        verdicts = doc.get("verdicts") if isinstance(doc, dict) else None
        if not isinstance(verdicts, dict):
            return set()
        return {str(k) for k, v in verdicts.items() if isinstance(v, dict) and v.get("verdict") == "closed"}
    except Exception:
        return set()


def load_pool_flagged_internships(
    s3: Any,
    bucket: str,
    pool_key: str,
    sb_url: str,
    sb_key: str,
    prior_closed_ids: set[str] | None = None,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    body = s3.get_object(Bucket=bucket, Key=pool_key)["Body"]
    now_utc = dt.datetime.now(dt.timezone.utc)
    pool_total = 0
    by_id: dict[str, dict[str, Any]] = {}
    for raw_line in body.iter_lines():
        if not raw_line:
            continue
        pool_total += 1
        row = json.loads(raw_line)
        if is_sjd_scoped_internship(row, now_utc):
            by_id[str(row["id"])] = row
    ids = list(by_id.keys())

    headers = {
        "apikey": sb_key,
        "Authorization": f"Bearer {sb_key}",
        "Accept": "application/json",
    }
    found: set[str] = set()
    active_ids: set[str] = set()
    flagged_by_id: dict[str, dict[str, Any]] = {}

    for i in range(0, len(ids), 40):
        chunk = ids[i : i + 40]
        in_clause = ",".join('"' + x.replace("\\", "\\\\").replace('"', '\\"') + '"' for x in chunk)
        q = urllib.parse.urlencode({
            "select": "source_id,is_active,job_url,deactivated_reason",
            "source_id": f"in.({in_clause})",
        })
        req = urllib.request.Request(f"{sb_url.rstrip('/')}/rest/v1/jobs?{q}", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        for r in rows:
            sid = r["source_id"]
            found.add(sid)
            if r.get("is_active") is False:
                if sid not in flagged_by_id:
                    j = by_id[sid]
                    url = (j.get("apply_url") or j.get("url") or r.get("job_url") or "").strip()
                    flagged_by_id[sid] = {
                        "source_id": sid,
                        "url": url,
                        "company": j.get("company_name") or "",
                        "role": j.get("title") or "",
                        "family": detect_family(sid, url),
                    }
            else:
                active_ids.add(sid)

    # If a source_id has both an active and inactive row in DB, treat as active unless previously confirmed closed.
    for sid in active_ids:
        flagged_by_id.pop(sid, None)

    # Re-verify previously confirmed-closed internships still in pre-gate scope even if DB re-activated them.
    prior_carryover = 0
    for sid in sorted(prior_closed_ids or ()):
        if sid in by_id and sid not in flagged_by_id:
            j = by_id[sid]
            url = (j.get("apply_url") or j.get("url") or "").strip()
            flagged_by_id[sid] = {
                "source_id": sid,
                "url": url,
                "company": j.get("company_name") or "",
                "role": j.get("title") or "",
                "family": detect_family(sid, url),
            }
            prior_carryover += 1

    flagged = list(flagged_by_id.values())
    active_count = len(active_ids)
    counts = {
        "pool_total": pool_total,
        "sjd_internships": len(by_id),
        "db_matched": len(found),
        "db_active": active_count,
        "db_inactive_flagged": len(flagged) - prior_carryover,
        "prior_closed_rechecked": prior_carryover,
        "total_candidates": len(flagged),
        "db_not_found": len(ids) - len(found),
    }
    return counts, flagged


def run_cycle(
    items: list[dict[str, Any]],
    verifier: Verifier,
    max_workers: int = 8,
) -> dict[str, dict[str, Any]]:
    wd_items = [x for x in items if x["family"] == "workday"]
    non_wd_items = [x for x in items if x["family"] != "workday"]
    verdicts: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def run_non_wd() -> None:
        if not non_wd_items:
            return
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(verifier.check_non_workday, item): item["source_id"] for item in non_wd_items}
            for fut in as_completed(futs):
                sid = futs[fut]
                rec = fut.result()
                with lock:
                    verdicts[sid] = rec

    t_non_wd = threading.Thread(target=run_non_wd, daemon=True)
    t_non_wd.start()
    wd_results = verifier.check_workday_batch(wd_items)
    with lock:
        verdicts.update(wd_results)
    t_non_wd.join()
    return verdicts


def summarize_verdicts(verdicts: dict[str, dict[str, Any]]) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    overall = Counter({"alive": 0, "closed": 0, "unknown": 0})
    by_fam: dict[str, Counter[str]] = defaultdict(Counter)
    for rec in verdicts.values():
        v = rec["verdict"]
        f = rec["family"]
        overall[v] += 1
        by_fam[f][v] += 1
    by_fam_dict = {
        f: {k: by_fam[f].get(k, 0) for k in ("alive", "closed", "unknown")}
        for f in sorted(by_fam.keys(), key=lambda k: -sum(by_fam[k].values()))
    }
    return dict(overall), by_fam_dict


def selftest() -> int:
    today = dt.date(2026, 12, 12)

    assert parse_workday_url("https://cisco.wd5.myworkdayjobs.com/en-US/Cisco_Careers/job/MA/Eng_123?foo=1") == (
        "cisco.wd5.myworkdayjobs.com", "cisco", "Cisco_Careers", "/job/MA/Eng_123"
    )
    assert parse_workday_url("https://wd1.myworkdaysite.com/snap/job/LA/Eng_1") is None
    assert parse_greenhouse("greenhouse-tanium-8181019", "https://job-boards.greenhouse.io/tanium/jobs/8181019") == ("tanium", "8181019", True)
    assert parse_greenhouse("greenhouse-pinterest-8443069", "https://www.pinterestcareers.com/jobs/?gh_jid=8443069") == ("pinterest", "8443069", False)
    assert parse_oracle("https://iawmqy.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/297775") == (
        "https://iawmqy.fa.ocs.oraclecloud.com", "CX_1001", "297775"
    )
    assert parse_ashby("https://jobs.ashbyhq.com/skydio/1ac972b1-8094-4765-8869-63e1c4d50dea/application") == (
        "skydio", "1ac972b1-8094-4765-8869-63e1c4d50dea"
    )
    assert parse_lever("https://jobs.lever.co/tri/16ca9377-715c-44e2-a0de-494e3d2bb5a3/apply") == (
        "tri", "16ca9377-715c-44e2-a0de-494e3d2bb5a3"
    )
    assert parse_smartrecruiters("https://jobs.smartrecruiters.com/VeoliaEnvironnementSA/744000165159339") == (
        "VeoliaEnvironnementSA", "744000165159339"
    )

    assert classify_workday_response(200, {"x-proxy-status": "200"}, json.dumps({"jobPostingInfo": {"posted": True, "canApply": True}}).encode(), today)[0] == "alive"
    assert classify_workday_response(200, {"x-proxy-status": "200"}, json.dumps({"jobPostingInfo": {"posted": True, "canApply": False}}).encode(), today)[0] == "closed"
    assert classify_workday_response(200, {"x-proxy-status": "200"}, json.dumps({"jobPostingInfo": {"posted": True, "canApply": True, "endDate": "2026-12-01"}}).encode(), today)[0] == "closed"
    assert classify_workday_response(404, {"x-proxy-status": "404"}, json.dumps({"errorCode": "S21"}).encode(), today)[0] == "closed"
    assert classify_workday_response(403, {"x-proxy-status": "403"}, json.dumps({"errorCode": "S22"}).encode(), today)[0] == "closed"
    assert classify_workday_response(403, {"x-proxy-status": "403"}, b"forbidden", today)[0] == "unknown"
    v429, r429, retry429 = classify_workday_response(429, {}, b"rate limited", today)
    assert v429 == "unknown" and retry429 is True and "proxy" in r429
    v429w, r429w, retry429w = classify_workday_response(429, {"x-proxy-status": "429"}, b"rate limited", today)
    assert v429w == "unknown" and retry429w is True and "wd" in r429w

    assert classify_greenhouse_response(404, b"{}", True, today)[0] == "closed"
    assert classify_greenhouse_response(404, b"{}", False, today)[0] == "unknown"
    assert classify_greenhouse_response(200, b'{"title":"Intern"}', False, today)[0] == "alive"

    assert classify_oracle_response(200, b'{"items":[{"Id":1}],"count":1}')[0] == "alive"
    assert classify_oracle_response(200, b'{"items":[],"count":0}')[0] == "closed"
    assert classify_oracle_response(500, b"")[0] == "unknown"
    assert classify_ashby_response(200, b'{"data":{"jobPosting":{"id":"1","isListed":true}}}')[0] == "alive"
    assert classify_ashby_response(200, b'{"data":{"jobPosting":null}}')[0] == "closed"
    assert classify_ashby_response(200, b'{"data":{"jobPosting":{"id":"1","isListed":false}}}')[0] == "unknown"
    assert classify_lever_response(200, b'{"id":"abc"}')[0] == "alive"
    assert classify_lever_response(404, b"")[0] == "closed"
    assert classify_smartrecruiters_response(200, b'{"id":"123"}')[0] == "alive"
    assert classify_smartrecruiters_response(404, b'{"code":"RESOURCE_NOT_FOUND"}')[0] == "closed"
    assert classify_phenom_response(410, b"")[0] == "closed"
    assert classify_phenom_response(404, b"")[0] == "unknown"

    rr = round_robin_by_tenant(
        [{"id": 1, "h": "a"}, {"id": 2, "h": "a"}, {"id": 3, "h": "b"}, {"id": 4, "h": "c"}],
        lambda x: x["h"],
    )
    assert [x["h"] for x in rr] == ["a", "b", "c", "a"]

    calls = {"n": 0}
    def fake_req(url, headers=None, data=None, timeout=20, max_bytes=131072):
        if "wd-fetch-proxy" in url:
            calls["n"] += 1
            if calls["n"] == 1:
                return 429, {"x-proxy-status": "429", "retry-after": "0.01"}, b""
            return 404, {"x-proxy-status": "404"}, b'{"errorCode":"S21"}'
        return 404, {}, b"no available cache"

    v = Verifier("tok", wd_global_gap=0.0, wd_tenant_gap=0.0, wd_max_retries=2, wd_429_backoff=0.0, other_host_gap=0.0, requester=fake_req)
    out = run_cycle([
        {"source_id": "workday-a-s-1", "url": "https://a.wd5.myworkdayjobs.com/s/job/X/Role_1", "family": "workday"},
        {"source_id": "tiktok-123", "url": "https://lifeattiktok.com/position/123", "family": "other:tiktok"},
    ], v, max_workers=2)
    assert out["workday-a-s-1"]["verdict"] == "closed" and calls["n"] == 2
    assert out["tiktok-123"]["verdict"] == "unknown"

    # Pre-gate all_jobs.json scope matching produce-sjd-jobs.js
    now_ref = dt.datetime(2026, 12, 14, 12, 0, 0, tzinfo=dt.timezone.utc)
    base_row = {
        "id": "workday-a-1",
        "tags": {"locations": ["us"], "domains": ["software"], "employment": "internship"},
        "posted_at": "2026-10-01T00:00:00Z",
    }
    assert is_sjd_scoped_internship(base_row, now_ref) is True
    assert is_sjd_scoped_internship({**base_row, "posted_at": "2026-08-01T00:00:00Z"}, now_ref) is False  # >120d
    assert is_sjd_scoped_internship({**base_row, "posted_at": None}, now_ref) is True  # missing posted_at passes
    assert is_sjd_scoped_internship({**base_row, "posted_at": "not-a-date"}, now_ref) is True  # invalid passes
    assert is_sjd_scoped_internship({**base_row, "tags": {"locations": ["ca"], "domains": ["software"], "employment": "internship"}}, now_ref) is False
    assert is_sjd_scoped_internship({**base_row, "tags": {"locations": ["us"], "domains": ["finance"], "employment": "internship"}}, now_ref) is False
    assert is_sjd_scoped_internship({**base_row, "tags": {"locations": ["us"], "domains": ["it"], "employment": "internship"}}, now_ref) is True  # IT is a technology domain since 2026-12-30
    assert is_sjd_scoped_internship({**base_row, "tags": {"locations": ["us"], "domains": ["product"], "employment": "internship"}}, now_ref) is False  # a product-only internship left the artifact
    assert is_sjd_scoped_internship({**base_row, "tags": {"locations": ["us"], "domains": ["software"], "employment": "entry_level"}}, now_ref) is False

    print("inf-intern-employer-verdicts: all self-tests passed")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Verify employer liveness for DB-inactive served internships")
    ap.add_argument("--self-test", action="store_true", help="Run offline deterministic tests")
    ap.add_argument("--dry-run", action="store_true", help="Run checks without uploading to R2")
    ap.add_argument("--publish", action="store_true", help="Upload verdict JSON to R2")
    ap.add_argument("--limit", type=int, default=0, help="Check only first N flagged internships (0 = all)")
    ap.add_argument("--out", default="", help="Write JSON output to local file")
    ap.add_argument("--pool-key", default=DEFAULT_POOL_KEY, help=f"R2 pre-gate pool artifact key (default: {DEFAULT_POOL_KEY})")
    ap.add_argument("--r2-key", default=DEFAULT_OUT_KEY, help=f"R2 destination key (default: {DEFAULT_OUT_KEY})")
    ap.add_argument("--wd-global-gap", type=float, default=0.35, help="Seconds between wd-fetch-proxy calls")
    ap.add_argument("--wd-tenant-gap", type=float, default=3.0, help="Seconds between same-tenant Workday calls")
    ap.add_argument("--workers", type=int, default=8, help="Concurrent workers for non-Workday ATS checks")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if args.self_test:
        return selftest()
    if not args.dry_run and not args.publish:
        print("Specify --dry-run or --publish (or --self-test)", file=sys.stderr)
        return 2

    import boto3
    from botocore.config import Config

    need = [k for k in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY") if not os.environ.get(k)]
    if need:
        print(f"Missing required env vars: {need}", file=sys.stderr)
        return 2

    t0 = time.monotonic()
    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )
    bucket = os.environ["R2_BUCKET_NAME"]

    prior_closed = load_prior_closed_ids(s3, bucket, args.r2_key)
    counts, flagged = load_pool_flagged_internships(
        s3, bucket, args.pool_key, os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"],
        prior_closed_ids=prior_closed,
    )
    if args.limit > 0:
        flagged = flagged[: args.limit]

    print(
        f"Loaded pool={counts['pool_total']}, sjd_interns={counts['sjd_internships']}, "
        f"db_inactive={counts['db_inactive_flagged']}, prior_closed_rechecked={counts['prior_closed_rechecked']}, "
        f"checking={len(flagged)}",
        file=sys.stderr,
    )

    verifier = Verifier(
        proxy_token=os.environ.get("DATA_PROXY_TOKEN", ""),
        wd_global_gap=args.wd_global_gap,
        wd_tenant_gap=args.wd_tenant_gap,
    )
    verdicts = run_cycle(flagged, verifier, max_workers=args.workers)
    elapsed = round(time.monotonic() - t0, 2)
    overall, by_fam = summarize_verdicts(verdicts)

    payload = {
        "schema_version": 1,
        "generated_at": utc_now_iso(),
        "producer": "projects/zjp/scripts/inf-intern-employer-verdicts.py",
        "ruling": "RULINGS.md 2026-12-03: hide only confirmed closed; leave unknown listed",
        "source_pool_key": args.pool_key,
        "partial_limit": args.limit if args.limit > 0 else None,
        "runtime_seconds": elapsed,
        "summary": {
            **counts,
            "checked": len(verdicts),
            "verdicts": overall,
            "by_family": by_fam,
        },
        "verdicts": verdicts,
    }

    body_bytes = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(body_bytes)

    if args.publish:
        if args.limit > 0:
            print("Refusing --publish with --limit > 0 (partial cycle must not overwrite full verdict file)", file=sys.stderr)
            return 2
        if not verdicts:
            print("Refusing --publish with 0 verdicts (empty cycle must not overwrite existing verdict file)", file=sys.stderr)
            return 2
        s3.put_object(
            Bucket=bucket,
            Key=args.r2_key,
            Body=body_bytes,
            ContentType="application/json",
        )
        head = s3.head_object(Bucket=bucket, Key=args.r2_key)
        print(
            f"Published s3://{bucket}/{args.r2_key} ({head['ContentLength']} bytes, etag={head['ETag']})",
            file=sys.stderr,
        )

    print(json.dumps({
        "generated_at": payload["generated_at"],
        "r2_key": args.r2_key if args.publish else None,
        "runtime_seconds": elapsed,
        "summary": payload["summary"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
