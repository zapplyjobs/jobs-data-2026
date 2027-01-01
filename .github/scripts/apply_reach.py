#!/usr/bin/env python3
"""apply_reach.py — does an Apply link reach the employer? (OUT)

One classifier for every OUT surface. out-apply-reach.yml runs it hourly. It reads the Apply
URLs of the Discord job-post embeds (R2 data/embed-evidence.json, written by the Discord
verifier) and of three rotating board READMEs, follows each link to its employer once, and
keeps a day of readings (the pool) in R2 data/out-apply-reach.json. The OUT verifier judges
that file (aspect apply_reach) on the floor and the minimum pool that out-canary-thresholds.json
carries; the sampler measures and judges nothing.

Why a day and not an hour (operator word 2026-12-25, RULINGS.md): one hour's Discord sample is
whichever employer posted in that hour, so the hourly share swung from 0 to 95 percent in 39
hours with the employer mix alone. Each link is read once inside the window.

Verdicts per link:
  live       the employer still serves the posting
  dead       the employer says it is closed or gone: its own closed state, a requisition it no
             longer lists, a 410, or a 404 that a browser-shaped read confirms
  uncertain  nothing proved either way (blocked, refused, rate-limited, login-walled, unknown
             shape): not measured, and counted by class so the unread share is published
  legacy     a tracked zapply.jobs/l/d/ shortlink (retired 2026-12-23): counted apart

A refused reader is never a dead link. Two lessons of 2026-12-27, each measured before it was
fixed: an Oracle requisition id is the whole slug (`REQ_832884` as readily as `20293061`), and
cutting it at the first underscore asked the employer's API for a requisition named "REQ" on
160 of 392 links over five weeks, every one read dead while the postings were open; and a 404
that follows the request headers (ByteDance's and LifeAt's login-walled apply pages answer 200
to a browser) says the reader was refused, not that the posting closed.

Env: R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_ENDPOINT, R2_BUCKET_NAME; DATA_PROXY_TOKEN
     routes Workday reads through wd-fetch-proxy (without it a rate-limited read is uncertain).
Usage: python3 .github/scripts/apply_reach.py
       python3 .github/scripts/apply_reach.py --dry-run   (reads and classifies; writes nothing)
       python3 .github/scripts/apply_reach.py --self-test
       python3 .github/scripts/apply_reach.py --links file.json   (a JSON list of URLs; prints each verdict)
"""
import contextlib, datetime, io, json, os, random, re, sys, time, types, urllib.error, urllib.parse, urllib.request
from collections import Counter

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) zapply-apply-reach/1.0"
BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                   "Accept": "text/html,application/xhtml+xml"}
BOT_BLOCKED_HOSTS = ("tesla.com", "citadel.com")
CLOSED_STATUS = {404, 410}
LEGACY_RE = re.compile(r"^https?://(?:www\.)?zapply\.jobs/l/d/", re.I)
WD_PROXY_BASE = "https://wd-fetch-proxy.wild-queen-069e.workers.dev/?url="
WD_PROXY_UA = "Mozilla/5.0 (compatible; job-board-bot/1.0)"
WD_GLOBAL_GAP, WD_TENANT_GAP, WD_MAX_RETRIES = 0.4, 3.0, 2
_WD_GLOBAL_NEXT, _WD_TENANT_NEXT = 0.0, {}

WINDOW_H = 24               # the pool keeps one day of readings (operator word 2026-12-25)
DISCORD_NEW_PER_RUN = 60    # newest unread Discord links an hour, so a heavy day clears inside the window
DISCORD_SCAN = 600          # newest distinct embed URLs looked at to find them (no request is made)
DIGEST_NEW_PER_RUN = 30     # newest unread daily-digest links an hour
DIGEST_SCAN = 300
BOARD_SAMPLE = 10           # links a board
BOARDS_AN_HOUR = 3
EVIDENCE_MAX_AGE_MIN = 120  # the Discord mirror is rewritten after every posting run
DIGEST_MAX_AGE_MIN = 28 * 60  # daily digest runs at 13:00 UTC (28h freshness buffer)
ARTIFACT_VERSION = 2
ARTIFACT_KEY = "data/out-apply-reach.json"
EVIDENCE_KEY = "data/embed-evidence.json"
DIGEST_EVIDENCE_KEY = "data/digest-evidence.json"
HEALTH_KEY = "data/out-health-check.json"

FAMILY = [("ashbyhq.com", "ashby"), ("greenhouse.io", "greenhouse"),
          ("myworkdayjobs.com", "workday"), ("lever.co", "lever"),
          ("oraclecloud.com", "oracle"), ("icims.com", "other"), ("tal.net", "other"),
          ("avature", "other"), ("breezy.hr", "other"), ("eightfold.ai", "other"),
          ("successfactors", "other"), ("smartrecruiters.com", "other"), ("workable.com", "other")]


def family_of(url):
    for pat, fam in FAMILY:
        if pat in url:
            return fam
    return "other"


def strip_tracking(url):
    """Drop our own tag so a link reads the same everywhere it is printed."""
    return re.sub(r"[?&]utm_source=zapply", "", url).replace("?&", "?").rstrip("?")


def fetch(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:65536]
    except Exception:
        return None, b""


def st_label(st):
    return "no answer" if st is None else str(st)


def bot_blocked(url):
    """True when the link's own host is one the sampler cannot read (it blocks automated reads)."""
    host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in BOT_BLOCKED_HOSTS)


# --- Workday: the CXS detail API is the truth; a page that declares closed overrides it.
WD_SITE_RE = re.compile(r"https?://([\w-]+\.wd\d+\.myworkdayjobs\.com)/([^?]*)$")


def wd_parse(url):
    """A Workday posting URL -> (tenant_host, tenant, site, ext), or None."""
    m = WD_SITE_RE.match(url)
    if not m:
        return None
    tenant_host = m.group(1)
    segs = [s for s in m.group(2).split("/") if s]
    if "job" not in segs:
        return None
    jidx = segs.index("job")
    if jidx < 1:
        return None
    return tenant_host, tenant_host.split(".")[0], segs[jidx - 1], "/" + "/".join(segs[jidx:])


def fetch_wd_cxs(api_url, tenant_host, proxy_token=None):
    """Workday CXS through wd-fetch-proxy, with per-tenant pacing and a 429 backoff."""
    global _WD_GLOBAL_NEXT
    tok = os.environ.get("DATA_PROXY_TOKEN", "") if proxy_token is None else proxy_token
    if tok:
        req_url = WD_PROXY_BASE + urllib.parse.quote(api_url, safe="")
        req_headers = {"User-Agent": WD_PROXY_UA, "Accept": "application/json", "X-Proxy-Token": tok}
        proxied = True
    else:
        req_url, req_headers, proxied = api_url, {"Accept": "application/json"}, False
    st, body = None, b""
    for attempt in range(WD_MAX_RETRIES + 1):
        now = time.monotonic()
        ready = max(_WD_GLOBAL_NEXT, _WD_TENANT_NEXT.get(tenant_host, 0.0))
        if ready > now:
            time.sleep(ready - now)
        st, body = fetch(req_url, headers=req_headers)
        after = time.monotonic()
        _WD_GLOBAL_NEXT = after + WD_GLOBAL_GAP
        _WD_TENANT_NEXT[tenant_host] = after + WD_TENANT_GAP
        if st != 429 or attempt >= WD_MAX_RETRIES:
            return st, body, proxied
        backoff = 4.0 * (attempt + 1)
        _WD_TENANT_NEXT[tenant_host] = after + backoff
        time.sleep(backoff)
    return st, body, proxied


def check_workday(url):
    parsed = wd_parse(url)
    if not parsed:
        return "uncertain", "workday url shape unmatched"
    tenant_host, tenant, site, ext = parsed
    st, body, proxied = fetch_wd_cxs(f"https://{tenant_host}/wday/cxs/{tenant}/{site}{ext}", tenant_host)
    try:
        j = json.loads(body or b"{}")
    except Exception:
        j = {}
    if st == 200 and isinstance(j, dict) and j.get("jobPostingInfo"):
        info = j["jobPostingInfo"]
        end = info.get("endDate")
        if end:
            try:
                if datetime.date.fromisoformat(str(end)[:10]) < datetime.date.today():
                    return "dead", "declared endDate past"
            except ValueError:
                pass
        if info.get("posted") is False or info.get("canApply") is False:
            return "dead", f"cxs posted={info.get('posted')} canApply={info.get('canApply')}"
        st2, body2 = fetch(url)
        if st2 == 200:
            head = body2[:65536].decode("utf-8", "ignore")
            if re.search(r"job is no longer (available|accepting)|no longer accepting (applications|applications for this)", head, re.I):
                return "dead", "page declares closed while cxs still serves the posting"
        return "live", f"cxs posted={info.get('posted')} canApply={info.get('canApply')}"
    if st == 403 and j.get("errorCode") == "S22":
        return "dead", "cxs S22 (closed requisition)"
    if st == 404 and j.get("errorCode") == "S21":
        return "dead", "cxs S21 (not found)"
    if st == 429 and not proxied:
        return "uncertain", "cxs 429 (direct read; DATA_PROXY_TOKEN unset)"
    return "uncertain", f"cxs {st_label(st)} no postingInfo"


def check_greenhouse(url):
    m = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url)
    if not m:
        return "uncertain", "no board/id"
    st, body = fetch(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}",
                     headers={"Accept": "application/json"})
    if st == 200 and b'"title"' in body:
        try:
            dl = json.loads(body).get("application_deadline")
            if dl and datetime.date.fromisoformat(str(dl)[:10]) < datetime.date.today():
                return "dead", "declared application_deadline past"
        except (ValueError, json.JSONDecodeError):
            pass
        return "live", "boards-api title present"
    if st == 404:
        return "dead", "boards-api job not found"
    return "uncertain", f"boards-api {st_label(st)}"


ORACLE_RE = re.compile(r"^(https?://[^/]+)/.*?/sites/([^/?#]+)/job/([^/?#]+)")


def oracle_parts(url):
    """An Oracle Recruiting posting URL -> (base, site token, requisition id), or None. The id is
    the whole slug: a tenant writes it as `REQ_832884` as readily as `20293061` (160 and 232 of
    five weeks of Discord links)."""
    m = ORACLE_RE.match(url)
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3)


def check_oracle(url):
    parts = oracle_parts(url)
    if not parts:
        return "uncertain", "no oracle site and requisition in the url"
    base, site, req_id = parts
    api = (f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
           f"?expand=all&onlyData=true&finder=ById%3BId%3D%22{req_id}%22%2CsiteNumber%3D{site}")
    st, body = fetch(api, headers={"Accept": "application/json"})
    try:
        j = json.loads(body or b"{}")
    except Exception:
        j = {}
    if st == 200 and isinstance(j, dict):
        if j.get("items"):
            return "live", "requisition items populated"
        if j.get("count") == 0:
            return "dead", "the employer's requisition API lists none for this id"
    return "uncertain", f"hcmRestApi {st_label(st)}"


def check_lever(url):
    m = re.search(r"lever\.co/([A-Za-z0-9-]+)/([A-Za-z0-9]{8}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{12})", url)
    if not m:
        return "uncertain", "no company/uuid"
    st, _ = fetch(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}?mode=json")
    if st == 200:
        return "live", "postings api 200"
    if st == 404:
        return "dead", "postings api not found"
    return "uncertain", f"postings api {st_label(st)}"


def check_ashby(url):
    st, _ = fetch(url)
    if st == 410:
        return "dead", "page 410 (gone)"
    if st == 200:
        return "live", "page 200"
    return "uncertain", f"page {st_label(st)}"


NOT_FOUND_TITLE = re.compile(r"<title>[^<]*(404|not found|page not found)[^<]*</title>", re.I)


def check_status_only(url):
    """A family with no API of its own: the page's status is all the employer tells. A bare 404 is
    read a second time, browser-shaped, before it counts: a login-walled apply page answers 404 to
    this reader and 200 to a browser, and that is a refused reader, not a closed posting."""
    st, body = fetch(url)
    if st == 200:
        if re.search(r"/404/?$", url):
            return "dead", "the url is the site's 404 page (served 200)"
        if NOT_FOUND_TITLE.search(body[:16384].decode("utf-8", "ignore")):
            return "dead", "title declares not-found (served 200)"
        return "live", "status 200 (status-only family)"
    if st == 410:
        return "dead", "status 410 (gone)"
    if st == 404:
        st2, _ = fetch(url, headers=BROWSER_HEADERS)
        if st2 == 200:
            return "uncertain", "login-walled or header-gated (404 to this reader, 200 to a browser)"
        if st2 == 404:
            return "dead", "status 404 on two reads (this reader, then a browser shape)"
        return "uncertain", f"status 404, then {st_label(st2)} to a browser shape"
    if st is None:
        return "uncertain", "no answer (the host did not respond)"
    if st in (401, 403, 429):
        return "uncertain", f"status {st} (the reader is refused or rate-limited)"
    return "uncertain", f"status {st}"


CHECKS = {"workday": check_workday, "greenhouse": check_greenhouse, "oracle": check_oracle,
          "lever": check_lever, "ashby": check_ashby}


def classify(raw_url):
    """(verdict, evidence) for one Apply link. Never raises."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return "uncertain", "no url"
    url = strip_tracking(raw_url.strip())
    if LEGACY_RE.match(url):
        return "legacy", "tracked shortlink (retired 2026-12-23)"
    if bot_blocked(url):
        return "uncertain", f"domain {urllib.parse.urlparse(url).netloc.removeprefix('www.')} blocks automated reads"
    fn = CHECKS.get(family_of(url))
    try:
        return fn(url) if fn else check_status_only(url)
    except Exception as e:
        return "uncertain", f"check error: {type(e).__name__}"


def unread_class(r):
    """Why a reading is not measured, in one of a few names, so a surface publishes what it cannot see."""
    v, ev = r.get("verdict"), str(r.get("evidence") or "")
    if v == "legacy":
        return "retired tracked form"
    if v != "uncertain":
        return None
    if ev.startswith("domain "):
        return "bot-blocked domain"
    if ev.startswith("login-walled"):
        return "login-walled"
    if ev.startswith("README unreadable"):
        return "unreadable surface"
    if "no answer" in ev or "the reader is refused" in ev or ev.endswith("429 (direct read; DATA_PROXY_TOKEN unset)"):
        return "refused or no answer"
    if re.search(r"(status|page|boards-api|postings api|cxs|hcmRestApi) (301|302|401|403|429)\b", ev):
        return "refused or no answer"
    return "unknown shape"


# --- the two surfaces
def plain(cell):
    """A README table cell as plain text: no markup, no link target, no image."""
    text = re.sub(r"<[^>]+>", "", cell)
    return re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text).strip("* ")


def parse_readme_links(txt, board):
    """The Apply links of a board README's job table, each with its company and role."""
    out = []
    for line in txt.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c for c in (plain(c) for c in line.split("|")) if c]
        company, role = (cells[0], cells[1]) if len(cells) >= 2 else ("?", "?")
        m = re.search(r'alt="Apply"[^>]*>\]\((https://[^)]+)\)', line)
        if m:
            out.append({"url": m.group(1).strip().replace(" ", "%20"), "company": company, "role": role, "board": board})
    return out


def board_sample(txt, board, n=BOARD_SAMPLE):
    """Every Apply link of a README, or a seeded ten of them (seeded by board and hour, so a reading can be re-run)."""
    links = parse_readme_links(txt, board)
    if len(links) > n:
        hour = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H")
        links = random.Random(f"{board}-{hour}").sample(links, n)
    return links


def discord_sample(evidence, max_tries=DISCORD_SCAN):
    """The newest distinct embed URLs of the Discord mirror, most recent first."""
    rows = evidence.get("evidence") if isinstance(evidence, dict) else evidence
    rows = [r for r in (rows or []) if isinstance(r, dict) and isinstance(r.get("embed"), dict)]
    rows.sort(key=lambda r: str(r.get("timestamp") or ""), reverse=True)
    out, seen = [], set()
    for r in rows:
        url = (r["embed"].get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "title": (r["embed"].get("title") or "")[:80], "message_id": r.get("messageId"),
                    "posted_at": r.get("timestamp")})
        if len(out) >= max_tries:
            break
    return out


def digest_sample(evidence, max_tries=DIGEST_SCAN):
    """Distinct Apply URLs emitted by the daily Discord digest."""
    rows = evidence.get("evidence") if isinstance(evidence, dict) else evidence
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    out, seen = [], set()
    for r in rows:
        url = (r.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "title": (r.get("title") or "")[:80], "company": (r.get("company") or "")[:60],
                    "channel": r.get("channel"), "posted_at": r.get("posted_at")})
        if len(out) >= max_tries:
            break
    return out


def iso_dt(text):
    try:
        t = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def iso_age_min(text, now):
    t = iso_dt(text)
    return (now - t).total_seconds() / 60 if t else None


def reading_key(r):
    return (r.get("surface"), r.get("key") or strip_tracking(str(r.get("url") or "")))


def in_window(r, now):
    t = iso_dt(r.get("read_at"))
    return t is not None and now - datetime.timedelta(hours=WINDOW_H) <= t <= now + datetime.timedelta(minutes=5)


def load_pool(prev, now):
    """The previous artifact's readings that are still inside the window. An artifact of another
    version, unreadable or malformed starts the pool empty: nothing is carried that is not a
    well-formed reading with a read time inside the window."""
    out = []
    if isinstance(prev, dict) and prev.get("version") == ARTIFACT_VERSION and isinstance(prev.get("samples"), list):
        out = [r for r in prev["samples"]
               if isinstance(r, dict) and (r.get("key") or isinstance(r.get("url"), str)) and in_window(r, now)]
    return out


def summarize(results):
    """Count one surface's readings. measured = live + dead; each unread reading is named by class,
    so a surface publishes the share of its links the sampler could not see."""
    c = Counter()
    families, classes, dead_by_family, dead_evidence = Counter(), Counter(), Counter(), Counter()
    for r in results:
        v = r.get("verdict") if r.get("verdict") in ("live", "dead", "uncertain", "legacy") else "uncertain"
        c[v] += 1
        families[r.get("family", "?")] += 1
        if v == "uncertain":
            cls = unread_class(dict(r, verdict=v))
            if cls:
                classes[cls] += 1
        if v == "dead":
            dead_by_family[r.get("family", "?")] += 1
            dead_evidence[str(r.get("evidence"))[:60]] += 1
    out = {"measured": c["live"] + c["dead"], "live": c["live"], "dead": c["dead"], "uncertain": c["uncertain"],
           "legacy": c["legacy"], "sampled": sum(c.values()), "families": dict(families),
           "unread_classes": dict(classes.most_common()), "dead_by_family": dict(dead_by_family),
           "dead_evidence": dict(dead_evidence.most_common(3))}
    if out["measured"] == 0:
        out["reason"] = (f"nothing measured: {c['uncertain']} uncertain, {c['legacy']} of the retired tracked form"
                         if (c["uncertain"] or c["legacy"]) else "no Apply links found")
    return out


def measure(links, surface, now):
    """Follow links once each; one reading per link."""
    results = []
    for l in links:
        url = strip_tracking(l["url"])
        verdict, evidence = classify(url)
        r = {"surface": surface, "url": url, "family": family_of(url), "verdict": verdict,
             "evidence": evidence, "read_at": now.isoformat()}
        r.update({k: l[k] for k in ("title", "message_id", "posted_at", "board", "company", "role", "channel") if l.get(k) is not None})
        results.append(r)
        time.sleep(0.2)
    return results


def board_order(health, hour, k=BOARDS_AN_HOUR):
    """The registry repos in this hour's reading order: the sorted names turned by the hour
    (k an hour), so every board comes first most days."""
    names = sorted({r.get("repo") for r in (health or {}).get("repos", []) if isinstance(r, dict) and r.get("repo")})
    if not names:
        return []
    start = (hour * k) % len(names)
    return [names[(start + i) % len(names)] for i in range(len(names))]


def walk_order(order, probe, k=BOARDS_AN_HOUR, max_failed=2):
    """Walk an order calling probe(board), which answers a list of links, [] for a README with
    no Apply link (a curated board), or None for a failed read. Stops once k boards carried
    links, or after max_failed failed reads. Returns (boards, failed)."""
    boards, failed = [], []
    for board in order:
        if len(boards) >= k or len(failed) >= 2:
            break
        links = probe(board)
        if links is None:
            failed.append(board)
        elif links:
            boards.append(board)
    return boards, failed


def r3(s3, bucket, key):
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8"))
    except Exception as e:
        print(f"{key}: unreadable ({type(e).__name__})")
        return None


def build_artifact(s3, bucket, now):
    """One run: carry the window's readings, read what is new, summarize per surface. Reads only;
    the caller decides whether the artifact is written."""
    pool = load_pool(r3(s3, bucket, ARTIFACT_KEY), now)
    have = {reading_key(r) for r in pool}
    fresh, notes = [], {"discord": None, "boards": None, "digest": None}
    mirror_age = None
    digest_age = None

    evidence = r3(s3, bucket, EVIDENCE_KEY)
    if not isinstance(evidence, dict):
        notes["discord"] = f"{EVIDENCE_KEY} unreadable"
    else:
        mirror_age = iso_age_min(evidence.get("generated_at"), now)
        cutoff = now - datetime.timedelta(hours=WINDOW_H)
        todo = [l for l in discord_sample(evidence)
                if ("discord", strip_tracking(l["url"])) not in have
                and (iso_dt(l.get("posted_at")) is None or iso_dt(l.get("posted_at")) >= cutoff)]
        fresh += measure(todo[:DISCORD_NEW_PER_RUN], "discord", now)
        if mirror_age is not None and mirror_age > EVIDENCE_MAX_AGE_MIN:
            notes["discord"] = f"the Discord mirror is {mirror_age:.0f} minutes old"

    digest_ev = r3(s3, bucket, DIGEST_EVIDENCE_KEY)
    if not isinstance(digest_ev, dict):
        notes["digest"] = f"{DIGEST_EVIDENCE_KEY} unreadable"
    else:
        digest_age = iso_age_min(digest_ev.get("generated_at"), now)
        digest_todo = [l for l in digest_sample(digest_ev)
                       if ("digest", strip_tracking(l["url"])) not in have]
        fresh += measure(digest_todo[:DIGEST_NEW_PER_RUN], "digest", now)
        if digest_age is not None and digest_age > DIGEST_MAX_AGE_MIN:
            notes["digest"] = f"the digest evidence is {digest_age:.0f} minutes old"

    cache = {}

    def probe(board):
        if board not in cache:
            st, body = fetch(f"https://raw.githubusercontent.com/zapplyjobs/{board}/main/README.md")
            cache[board] = None if st != 200 else board_sample(body.decode("utf-8", "ignore"), board)
        return cache[board]

    boards_read, failed_boards = walk_order(board_order(r3(s3, bucket, HEALTH_KEY), now.hour), probe)
    for board in failed_boards:
        fresh.append({"surface": "boards", "key": f"readme:{board}:{now.strftime('%Y%m%d%H')}", "url": "", "board": board,
                      "family": "?", "verdict": "uncertain", "evidence": "README unreadable", "read_at": now.isoformat()})
    for board in boards_read:
        links = [l for l in cache[board] if ("boards", strip_tracking(l["url"])) not in have]
        have |= {("boards", strip_tracking(l["url"])) for l in links}
        fresh += measure(links, "boards", now)

    pool += fresh
    surfaces = {}
    for surface in ("discord", "boards", "digest"):
        rows = [r for r in pool if r.get("surface") == surface]
        s = summarize(rows)
        times = sorted(t.isoformat() for t in (iso_dt(r.get("read_at")) for r in rows) if t)
        s["readings"] = len(rows)
        s["first_read_at"], s["last_read_at"] = (times[0], times[-1]) if times else (None, None)
        if notes[surface]:
            s["note"] = notes[surface]
        if surface == "boards":
            s["boards_read"] = sorted({r.get("board") for r in rows if r.get("board") and r.get("url")})
            s["boards_unreadable"] = sorted({r.get("board") for r in rows if not r.get("url") and r.get("board")})
        elif surface == "discord" and mirror_age is not None:
            s["mirror_age_min"] = round(mirror_age)
        elif surface == "digest" and digest_age is not None:
            s["evidence_age_min"] = round(digest_age)
        surfaces[surface] = s
    return {"version": ARTIFACT_VERSION, "generated_at": now.isoformat(), "window_h": WINDOW_H,
            "surfaces": surfaces, "samples": pool}


def run(now=None, dry=False):
    import boto3
    now = now or datetime.datetime.now(datetime.timezone.utc)
    env = os.environ
    bucket = env.get("R2_BUCKET_NAME", "zjp-data")
    s3 = boto3.client("s3", endpoint_url=env.get("R2_ENDPOINT"), aws_access_key_id=env.get("R2_ACCESS_KEY_ID"),
                      aws_secret_access_key=env.get("R2_SECRET_ACCESS_KEY"))
    art = build_artifact(s3, bucket, now)
    body = json.dumps(art, indent=1).encode()
    for name, s in art["surfaces"].items():
        print(f"{name}: live {s['live']}/{s['measured']} measured in {WINDOW_H}h; {s['uncertain']} uncertain, {s['legacy']} legacy"
              + (f"; {s.get('reason')}" if s.get("reason") else "") + (f"; {s['note']}" if s.get("note") else ""))
    if dry:
        print(f"dry run: {ARTIFACT_KEY} not written ({len(body)} bytes)")
        return art
    s3.put_object(Bucket=bucket, Key=ARTIFACT_KEY, Body=body, ContentType="application/json")
    print(f"wrote {ARTIFACT_KEY}")
    return art


def self_test():
    good = [True]

    def ok(name, cond):
        good[0] &= bool(cond)
        print(("  ok - " if cond else "  FAIL - ") + name)

    def with_fetch(responses, fn):
        """Replace fetch for one call: each request takes the next (status, body)."""
        orig, seen, seq = fetch, [], list(responses)

        def fake(url, timeout=20, headers=None):
            seen.append((url, headers))
            return seq.pop(0) if seq else (None, b"")

        globals()["fetch"] = fake
        try:
            return fn(), seen
        finally:
            globals()["fetch"] = orig

    ok("a tracked shortlink is legacy, never measured", classify("https://zapply.jobs/l/d/abc?s=discord")[:1] == ("legacy",))
    ok("no url is uncertain", classify("")[:1] == ("uncertain",) and classify(None)[:1] == ("uncertain",))
    ok("families", [family_of(u) for u in ("https://a.wd1.myworkdayjobs.com/x/job/y", "https://boards.greenhouse.io/x/jobs/1",
                                           "https://x.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/1",
                                           "https://jobs.ashbyhq.com/c/a", "https://jobs.lever.co/c/u")] == ["workday", "greenhouse", "oracle", "ashby", "lever"])
    ok("workday parts, our tag ignored", wd_parse(strip_tracking("https://tysonfoods.wd5.myworkdayjobs.com/TSN/job/Springdale/Data-Engineer-I_R0492784-2?utm_source=zapply"))
       == ("tysonfoods.wd5.myworkdayjobs.com", "tysonfoods", "TSN", "/job/Springdale/Data-Engineer-I_R0492784-2"))
    # Oracle: the id is the whole slug. Planted failure: the parse that cut `REQ_833162` at its
    # underscore read every Macy's link dead for five weeks.
    ok("oracle parts: a numeric id", oracle_parts("https://egup.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/20293061?utm_source=zapply")
       == ("https://egup.fa.us2.oraclecloud.com", "CX", "20293061"))
    ok("oracle parts: an id with an underscore is kept whole",
       oracle_parts("https://ebwh.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/REQ_833162")
       == ("https://ebwh.fa.us2.oraclecloud.com", "CX_1001", "REQ_833162"))
    (v, e), seen = with_fetch([(200, b'{"count": 1, "items": [{"title": "Retail Sales Associate"}]}')],
                              lambda: classify("https://ebwh.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/REQ_833162"))
    ok("oracle: the employer's API is asked for the whole id and a populated list is live",
       v == "live" and "Id%3D%22REQ_833162%22" in seen[0][0] and "%22REQ%22" not in seen[0][0])
    (v, e), _ = with_fetch([(200, b'{"count": 0, "items": []}')],
                           lambda: classify("https://ebwh.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/REQ_833162"))
    ok("oracle: an empty list on the whole id is dead", v == "dead")
    (v, e), _ = with_fetch([(403, b""), (200, b'{"count": 1, "items": [{}]}')],
                           lambda: classify("https://x.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/7?utm_source=zapply"))
    ok("oracle: a refused first read is uncertain, not retried into a verdict", v == "uncertain" and "403" in e)
    # A refused reader is never a dead link.
    (v, e), seen = with_fetch([(404, b""), (200, b"<html>login</html>")], lambda: classify("https://jobs.bytedance.com/en/resume/7671147251943213317/apply"))
    ok("a 404 that answers 200 to a browser is login-walled, never dead",
       v == "uncertain" and e.startswith("login-walled") and seen[1][1] == BROWSER_HEADERS)
    (v, e), _ = with_fetch([(404, b""), (404, b"")], lambda: classify("https://careers.example.com/jobs/1"))
    ok("a 404 that stays 404 for a browser is dead on two reads", v == "dead" and "two reads" in e)
    (v, e), _ = with_fetch([(404, b""), (403, b"")], lambda: classify("https://careers.example.com/jobs/1"))
    ok("a 404 then a refusal is uncertain", v == "uncertain")
    (v, e), seen = with_fetch([(200, b"<html>ok</html>")], lambda: classify("https://careers.example.com/jobs/1"))
    ok("a 200 on a status-only family is live on one read", v == "live" and len(seen) == 1)
    (v, e), _ = with_fetch([(410, b"")], lambda: classify("https://careers.example.com/jobs/1"))
    ok("a 410 is gone", v == "dead")
    (v, e), _ = with_fetch([(403, b"")], lambda: classify("https://epicgames.com/careers/jobs/1"))
    ok("a 403 is a refused reader", v == "uncertain" and unread_class({"verdict": v, "evidence": e}) == "refused or no answer")
    (v, e), _ = with_fetch([(None, b"")], lambda: classify("https://careers.example.com/jobs/1"))
    ok("no answer is uncertain, never a green zero and never dead", v == "uncertain" and e.startswith("no answer"))
    (v, e), seen = with_fetch([(200, b"<html>ok</html>")], lambda: classify("https://www.tesla.com/careers/job/1"))
    ok("a bot-blocked host is uncertain and is not requested", v == "uncertain" and seen == [] and unread_class({"verdict": v, "evidence": e}) == "bot-blocked domain")
    (v, e), seen = with_fetch([(200, b"<html>ok</html>")], lambda: classify("https://careers.example.com/tesla-model-3-engineer"))
    ok("'tesla' in a path on another host is read normally", v == "live" and len(seen) == 1)
    ok("our tag is stripped", strip_tracking("https://x.example/j?a=1&utm_source=zapply") == "https://x.example/j?a=1"
       and strip_tracking("https://x.example/j?utm_source=zapply") == "https://x.example/j")
    readme = ("# Board\n|**Company**|**Role**|**Apply**|\n|---|---|---|\n"
              "| **Acme** | [Engineer](https://x.example/1) | [<img src=\"img.png\" alt=\"Apply\" width=\"90\">](https://jobs.lever.co/acme/aaaabbbb-cccc-dddd-eeee-ffff00001111?utm_source=zapply) |\n"
              "| **Zen** | Analyst | [<img src=\"img.png\" alt=\"Apply\">](https://zapply.jobs/l/d/abc-1?s=gh-x) |\n")
    links = parse_readme_links(readme, "b")
    ok("README links with company and role", [l["url"] for l in links] == ["https://jobs.lever.co/acme/aaaabbbb-cccc-dddd-eeee-ffff00001111?utm_source=zapply",
                                                                        "https://zapply.jobs/l/d/abc-1?s=gh-x"]
       and links[0]["company"] == "Acme" and links[0]["role"] == "Engineer")
    big = "\n".join(f"| **C{i}** | R | [<img src=\"i.png\" alt=\"Apply\">](https://x.example/{i}) |" for i in range(40))
    ok("a small README keeps every link; a big one keeps ten", len(board_sample(readme, "b")) == 2 and len(board_sample(big, "b")) == 10)
    now = datetime.datetime(2026, 12, 23, 12, 0, tzinfo=datetime.timezone.utc)
    ev = {"generated_at": now.isoformat(), "evidence": [
        {"messageId": "1", "timestamp": "2026-12-23T11:00:00Z", "embed": {"url": "https://a.example/1", "title": "A"}},
        {"messageId": "2", "timestamp": "2026-12-23T11:30:00Z", "embed": {"url": "https://b.example/2", "title": "B"}},
        {"messageId": "3", "timestamp": "2026-12-23T11:40:00Z", "embed": {"url": "https://b.example/2", "title": "B again"}},
        {"messageId": "4", "timestamp": "2026-12-23T11:45:00Z", "embed": {}}]}
    ok("Discord sample: newest first, distinct, with a url", [x["url"] for x in discord_sample(ev)] == ["https://b.example/2", "https://a.example/1"])
    summ = summarize([{"verdict": v, "family": "f", "evidence": ""} for v in ("live", "live", "dead", "uncertain", "legacy")])
    ok("summary counts measured = live + dead and sampled = everything", (summ["measured"], summ["live"], summ["dead"], summ["uncertain"], summ["legacy"], summ["sampled"]) == (3, 2, 1, 1, 1, 5) and "reason" not in summ)
    ok("an all-legacy sample has a reason and nothing measured", summarize([{"verdict": "legacy"}])["reason"] == "nothing measured: 0 uncertain, 1 of the retired tracked form")
    summ = summarize([{"verdict": "uncertain", "evidence": "domain tesla.com blocks automated reads"},
                      {"verdict": "uncertain", "evidence": "domain tesla.com blocks automated reads"},
                      {"verdict": "uncertain", "evidence": "login-walled or header-gated (404 to this reader, 200 to a browser)"},
                      {"verdict": "uncertain", "evidence": "status 403 (the reader is refused or rate-limited)"},
                      {"verdict": "live", "evidence": ""}])
    ok("unread readings are counted by class, largest first", (summ["measured"], summ["sampled"], list(summ["unread_classes"].items()))
       == (1, 5, [("bot-blocked domain", 2), ("login-walled", 1), ("refused or no answer", 1)]))
    summ = summarize([{"verdict": "dead", "family": "workday", "evidence": "cxs S22 (closed requisition)"}, {"verdict": "live", "family": "workday", "evidence": ""}])
    ok("dead readings name their family and evidence", summ["dead_by_family"] == {"workday": 1} and list(summ["dead_evidence"]) == ["cxs S22 (closed requisition)"])
    ok("an unreadable surface, a refused reader and an unknown shape are named apart",
       unread_class({"verdict": "uncertain", "evidence": "README unreadable"}) == "unreadable surface"
       and unread_class({"verdict": "uncertain", "evidence": "hcmRestApi 302"}) == "refused or no answer"
       and unread_class({"verdict": "uncertain", "evidence": "cxs 200 no postingInfo"}) == "unknown shape")
    health = {"repos": [{"repo": "B"}, {"repo": "A"}, {"repo": "C"}, {"repo": "D"}]}
    ok("the order turns with the hour and covers every board", board_order(health, 0) == ["A", "B", "C", "D"] and board_order(health, 1) == ["D", "A", "B", "C"] and board_order(health, 2) == ["C", "D", "A", "B"])
    ok("no health artifact: no boards", board_order(None, 0) == [])
    plinks = {"A": [], "B": [{"url": "u"}], "C": None, "D": [{"url": "v"}]}
    ok("the walk reads the boards with links, steps past a curated one and names a failed read", walk_order(["A", "B", "D", "C"], lambda b: plinks[b]) == (["B", "D"], ["C"]))
    ok("the walk stops after two failed reads", walk_order(["C", "C", "B"], lambda b: plinks[b]) == ([], ["C", "C"]))
    ok("the walk takes k boards", walk_order(["A", "B", "D", "A", "B"], lambda b: plinks[b], k=2)[0] == ["B", "D"])

    # The pool: a day of readings, each link once.
    now = datetime.datetime(2026, 12, 27, 12, 0, tzinfo=datetime.timezone.utc)
    rd = lambda h, url, **kw: dict({"surface": "discord", "url": url, "verdict": "live", "evidence": "", "family": "workday",
                                    "read_at": (now - datetime.timedelta(hours=h)).isoformat()}, **kw)
    prev = {"version": 2, "samples": [rd(1, "https://a.example/1"), rd(23.9, "https://b.example/2"), rd(24.1, "https://c.example/3"),
                                      rd(-30, "https://d.example/4"), "junk", {"surface": "discord"}, rd(2, None)]}
    kept = load_pool(prev, now)
    ok("the pool keeps the window's readings and drops the rest (old, future, malformed)",
       [r["url"] for r in kept] == ["https://a.example/1", "https://b.example/2"])
    ok("an artifact of the hourly shape (version 1) starts the pool empty, nothing carried",
       load_pool({"generated_at": now.isoformat(), "surfaces": {"discord": {"measured": 20, "live": 4}}, "samples": [{"surface": "discord", "url": "https://a.example/1", "verdict": "dead"}]}, now) == [])
    ok("no previous artifact starts empty", load_pool(None, now) == [] and load_pool("x", now) == [])

    class FakeS3:
        def __init__(self, objects):
            self.objects, self.writes = objects, []

        def get_object(self, Bucket, Key):
            if Key not in self.objects:
                raise RuntimeError("NoSuchKey")
            return {"Body": FakeS3.Body(self.objects[Key])}

        def put_object(self, Bucket, Key, Body, ContentType):
            self.writes.append(Key)
            self.objects[Key] = Body

        class Body:
            def __init__(self, raw): self.raw = raw
            def read(self): return self.raw

    def enc(o): return json.dumps(o).encode()
    s3 = FakeS3({ARTIFACT_KEY: enc({}), EVIDENCE_KEY: enc({"generated_at": now.isoformat(), "evidence": [
        {"messageId": "1", "timestamp": "2026-12-27T11:30:00Z", "embed": {"url": "https://a.example/1", "title": "A"}},
        {"messageId": "2", "timestamp": "2026-12-27T11:40:00Z", "embed": {"url": "https://b.example/2", "title": "B"}},
        {"messageId": "9", "timestamp": "2026-12-26T11:00:00Z", "embed": {"url": "https://old.example/9", "title": "posted before the window"}}]}),
        DIGEST_EVIDENCE_KEY: enc({"generated_at": now.isoformat(), "evidence": [
        {"url": "https://digest.example/1", "title": "Digest Role", "company": "Acme", "channel": "swe-jobs", "posted_at": "2026-12-27T11:00:00Z"},
        {"url": "https://digest.example/1", "title": "Dup", "company": "Acme", "channel": "ai-jobs"}]}),
        HEALTH_KEY: enc({"repos": [{"repo": "B"}]})})
    orig_fetch = fetch
    fetch_calls = []

    README = b'| **C** | **R** | [<img src="i.png" alt="Apply">](https://board.example/1?utm_source=zapply) |\n'
    def fake_fetch(url, timeout=20, headers=None):
        fetch_calls.append(url)
        return (200, README) if "README" in url else (200, b"<html>" + url.split("/")[2].encode() + b"</html>")

    globals()["fetch"] = fake_fetch
    try:
        art1 = build_artifact(s3, "b", now)
        ok("a first run reads the window's new Discord, digest, and board links, each once",
           sorted(r["url"] for r in art1["samples"]) == ["https://a.example/1", "https://b.example/2", "https://board.example/1", "https://digest.example/1"]
           and art1["surfaces"]["discord"]["measured"] == 2 and art1["surfaces"]["digest"]["measured"] == 1 and art1["surfaces"]["boards"]["boards_read"] == ["B"])
        ok("a link posted before the window is not read", "https://old.example/9" not in [r["url"] for r in art1["samples"]])
        s3.objects[ARTIFACT_KEY] = enc(art1)
        later = now + datetime.timedelta(hours=1)
        s3.objects[EVIDENCE_KEY] = enc({"generated_at": later.isoformat(), "evidence": [
            {"messageId": "3", "timestamp": "2026-12-27T12:10:00Z", "embed": {"url": "https://c.example/3", "title": "C"}}]})
        art2 = build_artifact(s3, "b", later)
        ok("a second run carries the day's readings and reads only what is new",
           sorted(r["url"] for r in art2["samples"]) == ["https://a.example/1", "https://b.example/2", "https://board.example/1", "https://c.example/3", "https://digest.example/1"]
           and len(fetch_calls) == 7)
        s3.objects[ARTIFACT_KEY] = enc(art2)
        art3 = build_artifact(s3, "b", now + datetime.timedelta(hours=25))
        ok("a reading leaves the pool with its day", [r["url"] for r in art3["samples"] if r["url"] == "https://a.example/1"] == [] and art3["window_h"] == 24)
        ok("the artifact carries no floor: the sampler measures, the verifier judges", "floor" not in art3)
        s3.objects[EVIDENCE_KEY] = enc(None)
        art4 = build_artifact(s3, "b", now + datetime.timedelta(hours=24, minutes=30))
        ok("an unreadable mirror keeps the day's Discord readings and says so",
           art4["surfaces"]["discord"]["note"] == f"{EVIDENCE_KEY} unreadable" and art4["surfaces"]["discord"]["sampled"] > 0)
    finally:
        globals()["fetch"] = orig_fetch
    ok("building reads only: nothing was written", s3.writes == [])

    # run() writes only when it is not a dry run (boto3 is replaced by the fake client), and it
    # reads no environment variable it requires: the R2 names are removed for these two calls.
    fake_boto = types.SimpleNamespace(client=lambda *a, **kw: s3)
    orig_boto = sys.modules.get("boto3")
    saved_env = {k: os.environ.pop(k) for k in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
                 if k in os.environ}
    sys.modules["boto3"] = fake_boto
    globals()["fetch"] = fake_fetch   # run() must not reach the network from a self-test
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            run(now + datetime.timedelta(hours=26), dry=True)
        ok("a dry run writes nothing", s3.writes == [])
        s3.objects[ARTIFACT_KEY] = enc({})
        with contextlib.redirect_stdout(io.StringIO()):
            run(now + datetime.timedelta(hours=27), dry=False)
        ok("a live run writes the artifact once, with no R2 variable in the environment",
           s3.writes == [ARTIFACT_KEY] and json.loads(s3.objects[ARTIFACT_KEY])["version"] == 2)
    finally:
        if orig_boto is None:
            sys.modules.pop("boto3", None)
        else:
            sys.modules["boto3"] = orig_boto
        globals()["fetch"] = orig_fetch
        os.environ.update(saved_env)
    print("apply_reach self-test:", "PASS" if good[0] else "FAIL")
    return 0 if good[0] else 1


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    if "--links" in sys.argv:
        for u in json.load(open(sys.argv[sys.argv.index("--links") + 1], encoding="utf-8")):
            v, e = classify(u)
            print(f"{v:9s} {family_of(u):10s} {u[:110]}  | {e}")
        sys.exit(0)
    run(dry="--dry-run" in sys.argv)
