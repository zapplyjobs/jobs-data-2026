#!/usr/bin/env python3
"""apply_reach.py — does an Apply link reach the employer? (OUT)

One classifier for every OUT surface. out-apply-reach.yml runs it hourly. It samples the
Apply URLs of the newest Discord job-post embeds (R2 data/embed-evidence.json, written by
the Discord verifier) and the direct Apply links of three rotating board READMEs, follows
each link to its employer, and writes R2 data/out-apply-reach.json. The OUT verifier judges
that file (aspect apply_reach): RED under 90 percent on a full sample; a thin, missing or
stale sample reads "cannot know", never a green zero.

Why it exists (2026-12-23): every Discord Apply link was the tracked zapply.jobs/l/d/
shortlink, 60 of 60 sampled links landed on zapply.jobs/jobs for at least seven days, and
no instrument followed a link. The per-family recipes come from the session tool
out-link-truth.py.

Verdicts per link:
  live       the employer still serves the posting
  dead       the employer says it is closed or gone (a page that declares closed counts)
  uncertain  nothing answered that could tell (blocked, rate-limited, unknown shape): unmeasured
  legacy     a tracked zapply.jobs/l/d/ shortlink (retired from the daily digest 2026-12-23): counted apart, never measured

Why it exists (2026-12-23): no instrument followed a link that a surface prints, and the
daily digest's tracked links landed on zapply.jobs/jobs unnoticed. The same day a session
inferred a live link from the code and measured links of its own construction; this reads
what each surface prints and nothing else.

Env: R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_ENDPOINT, R2_BUCKET_NAME; DATA_PROXY_TOKEN
     routes Workday reads through wd-fetch-proxy (without it a rate-limited read is uncertain).
Usage: python3 .github/scripts/apply_reach.py
       python3 .github/scripts/apply_reach.py --self-test
       python3 .github/scripts/apply_reach.py --links file.json   (a JSON list of URLs; prints each verdict)
"""
import datetime, json, os, random, re, sys, time, urllib.error, urllib.parse, urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) zapply-apply-reach/1.0"
BOT_BLOCKED = ("tesla", "citadel")
CLOSED_STATUS = {404, 410}
LEGACY_RE = re.compile(r"^https?://(?:www\.)?zapply\.jobs/l/d/", re.I)
WD_PROXY_BASE = "https://wd-fetch-proxy.wild-queen-069e.workers.dev/?url="
WD_PROXY_UA = "Mozilla/5.0 (compatible; job-board-bot/1.0)"
WD_GLOBAL_GAP, WD_TENANT_GAP, WD_MAX_RETRIES = 0.4, 3.0, 2
_WD_GLOBAL_NEXT, _WD_TENANT_NEXT = 0.0, {}

DISCORD_SAMPLE = 20         # measured links an hour from Discord
DISCORD_MAX_TRIES = 40      # attempts at most, so a wall of uncertain answers cannot run long
BOARD_SAMPLE = 10           # measured links a board
BOARDS_AN_HOUR = 3
EVIDENCE_MAX_AGE_MIN = 120  # the Discord mirror is rewritten after every posting run
ARTIFACT_KEY = "data/out-apply-reach.json"
EVIDENCE_KEY = "data/embed-evidence.json"
HEALTH_KEY = "data/out-health-check.json"
FLOOR = 0.90

FAMILY = [("ashbyhq.com", "ashby"), ("greenhouse.io", "greenhouse"),
          ("myworkdayjobs.com", "workday"), ("lever.co", "lever"),
          ("oraclecloud.com", "oracle"), ("icims.com", "other"), ("tal.net", "other"),
          ("avature", "other"), ("breezy.hr", "other"), ("eightfold.ai", "other"),
          ("successfactors", "other"), ("smartrecruiters", "other"), ("workable.com", "other")]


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
    except Exception as e:
        return None, str(e).encode()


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
    return "uncertain", f"cxs {st} no postingInfo"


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
    return "uncertain", f"boards-api {st}"


ORACLE_RE = re.compile(r"^(https?://[^/]+)/.*?/sites/([^/]+)/job/([^/?#]+)")


def oracle_parts(url):
    """An Oracle Recruiting posting URL -> (base, site token, requisition id), or None."""
    m = ORACLE_RE.match(url)
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3).split("_")[0]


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
            return "dead", "requisition items empty (the page stays 200)"
    return "uncertain", f"hcmRestApi {st}"


def check_lever(url):
    m = re.search(r"lever\.co/([A-Za-z0-9-]+)/([A-Za-z0-9]{8}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{12})", url)
    if not m:
        return "uncertain", "no company/uuid"
    st, _ = fetch(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}?mode=json")
    if st == 200:
        return "live", "postings api 200"
    if st == 404:
        return "dead", "postings api not found"
    return "uncertain", f"postings api {st}"


def check_ashby(url):
    st, _ = fetch(url)
    if st in CLOSED_STATUS:
        return "dead", f"page {st}"
    if st == 200:
        return "live", "page 200"
    return "uncertain", f"page {st}"


CHECKS = {"workday": check_workday, "greenhouse": check_greenhouse, "oracle": check_oracle,
          "lever": check_lever, "ashby": check_ashby}


def classify(raw_url):
    """(verdict, evidence) for one Apply link. Never raises."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return "uncertain", "no url"
    url = strip_tracking(raw_url.strip())
    if LEGACY_RE.match(url):
        return "legacy", "tracked shortlink (retired 2026-12-23)"
    for dom in BOT_BLOCKED:
        if dom in url:
            return "uncertain", f"domain {dom} blocks automated reads"
    fn = CHECKS.get(family_of(url))
    if fn is None:
        st, body = fetch(url)
        if st in CLOSED_STATUS:
            return "dead", f"status {st}"
        if st == 200:
            if re.search(r"/404/?$", url):
                return "dead", "the url is the site's 404 page (served 200)"
            if re.search(r"<title>[^<]*(404|not found|page not found)[^<]*</title>", body[:16384].decode("utf-8", "ignore"), re.I):
                return "dead", "title declares not-found (served 200)"
            return "live", "status 200 (status-only family)"
        return "uncertain", f"status {st}"
    try:
        return fn(url)
    except Exception as e:
        return "uncertain", f"check error: {type(e).__name__}"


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


def discord_sample(evidence, max_tries=DISCORD_MAX_TRIES):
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


def summarize(results):
    """Count one surface's links. measured = live + dead; anything else is named in the reason."""
    c = {"live": 0, "dead": 0, "uncertain": 0, "legacy": 0}
    families = {}
    for r in results:
        v = r.get("verdict") if r.get("verdict") in c else "uncertain"
        c[v] += 1
        families[r.get("family", "?")] = families.get(r.get("family", "?"), 0) + 1
    out = {"measured": c["live"] + c["dead"], "live": c["live"], "dead": c["dead"], "uncertain": c["uncertain"],
           "legacy": c["legacy"], "families": families}
    if out["measured"] == 0:
        out["reason"] = (f"nothing measured: {c['uncertain']} uncertain, {c['legacy']} of the retired tracked form"
                         if (c["uncertain"] or c["legacy"]) else "no Apply links found")
    return out


def measure(links, limit):
    """Follow links until `limit` of them are measured (live or dead)."""
    results, measured = [], 0
    for l in links:
        verdict, evidence = classify(l["url"])
        results.append(dict(l, verdict=verdict, evidence=evidence, family=family_of(l["url"])))
        measured += verdict in ("live", "dead")
        time.sleep(0.2)
        if measured >= limit:
            break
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
        if len(boards) >= k or len(failed) >= max_failed:
            break
        links = probe(board)
        if links is None:
            failed.append(board)
        elif links:
            boards.append(board)
    return boards, failed


def iso_age_min(text, now):
    try:
        return (now - datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))).total_seconds() / 60
    except Exception:
        return None


def r3(s3, bucket, key):
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8"))
    except Exception as e:
        print(f"{key}: unreadable ({type(e).__name__})")
        return None


def run(now=None):
    import boto3
    now = now or datetime.datetime.now(datetime.timezone.utc)
    bucket = os.environ.get("R2_BUCKET_NAME", "zjp-data")
    s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"], aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                      aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
    surfaces, samples = {}, []

    evidence = r3(s3, bucket, EVIDENCE_KEY)
    if not isinstance(evidence, dict):
        surfaces["discord"] = {"measured": 0, "live": 0, "reason": f"{EVIDENCE_KEY} unreadable"}
    else:
        results = measure(discord_sample(evidence), DISCORD_SAMPLE)
        summary = summarize(results)
        age = iso_age_min(evidence.get("generated_at"), now)
        summary["mirror_age_min"] = round(age) if age is not None else None
        if summary["measured"] == 0 and age is not None and age > EVIDENCE_MAX_AGE_MIN:
            summary["reason"] = f"the Discord mirror is {age:.0f} minutes old; " + summary.get("reason", "")
        surfaces["discord"] = summary
        samples += [dict(surface="discord", **{k: r.get(k) for k in ("title", "url", "verdict", "evidence", "family")}) for r in results]

    board_results, boards_read, cache = [], [], {}

    def probe(board):
        if board not in cache:
            st, body = fetch(f"https://raw.githubusercontent.com/zapplyjobs/{board}/main/README.md")
            cache[board] = None if st != 200 else board_sample(body.decode("utf-8", "ignore"), board)
        return cache[board]

    boards_read, failed_boards = walk_order(board_order(r3(s3, bucket, HEALTH_KEY), now.hour), probe)
    for board in failed_boards:
        board_results.append({"board": board, "verdict": "uncertain", "evidence": "README unreadable", "family": "?"})
    for board in boards_read:
        board_results += measure(cache[board], BOARD_SAMPLE)
    summary = summarize(board_results)
    summary["boards_read"] = boards_read
    summary["boards_unreadable"] = failed_boards
    if summary["measured"] == 0 and not summary.get("reason"):
        summary["reason"] = "no board README yielded an Apply link" + (f"; {len(failed_boards)} README reads failed" if failed_boards else "")
    surfaces["boards"] = summary
    samples += [dict(surface="boards", **{k: r.get(k) for k in ("board", "company", "role", "url", "verdict", "evidence", "family")}) for r in board_results]

    art = {"generated_at": now.isoformat(), "floor": FLOOR, "surfaces": surfaces, "samples": samples}
    s3.put_object(Bucket=bucket, Key=ARTIFACT_KEY, Body=json.dumps(art, indent=1).encode(), ContentType="application/json")
    for name, s in surfaces.items():
        print(f"{name}: live {s.get('live')}/{s.get('measured')} measured; {s.get('uncertain')} uncertain, {s.get('legacy')} legacy"
              + (f"; {s['reason']}" if s.get("reason") else ""))
    print(f"wrote {ARTIFACT_KEY}")
    return art


def self_test():
    now = datetime.datetime(2026, 12, 23, 12, 0, tzinfo=datetime.timezone.utc)
    good = [True]

    def ok(name, cond):
        good[0] &= bool(cond)
        print(("  ok - " if cond else "  FAIL - ") + name)

    ok("a tracked shortlink is legacy, never measured", classify("https://zapply.jobs/l/d/abc?s=discord")[:1] == ("legacy",))
    ok("no url is uncertain", classify("")[:1] == ("uncertain",) and classify(None)[:1] == ("uncertain",))
    ok("families", [family_of(u) for u in ("https://a.wd1.myworkdayjobs.com/x/job/y", "https://boards.greenhouse.io/x/jobs/1",
                                           "https://x.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/1",
                                           "https://jobs.ashbyhq.com/c/a", "https://jobs.lever.co/c/u")] == ["workday", "greenhouse", "oracle", "ashby", "lever"])
    ok("workday parts, our tag ignored", wd_parse(strip_tracking("https://tysonfoods.wd5.myworkdayjobs.com/TSN/job/Springdale/Data-Engineer-I_R0492784-2?utm_source=zapply"))
       == ("tysonfoods.wd5.myworkdayjobs.com", "tysonfoods", "TSN", "/job/Springdale/Data-Engineer-I_R0492784-2"))
    ok("oracle parts come from the url", oracle_parts("https://egup.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/20293061?utm_source=zapply")
       == ("https://egup.fa.us2.oraclecloud.com", "CX", "20293061"))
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
    ev = {"generated_at": now.isoformat(), "evidence": [
        {"messageId": "1", "timestamp": "2026-12-23T11:00:00Z", "embed": {"url": "https://a.example/1", "title": "A"}},
        {"messageId": "2", "timestamp": "2026-12-23T11:30:00Z", "embed": {"url": "https://b.example/2", "title": "B"}},
        {"messageId": "3", "timestamp": "2026-12-23T11:40:00Z", "embed": {"url": "https://b.example/2", "title": "B again"}},
        {"messageId": "4", "timestamp": "2026-12-23T11:45:00Z", "embed": {}}]}
    ok("Discord sample: newest first, distinct, with a url", [x["url"] for x in discord_sample(ev)] == ["https://b.example/2", "https://a.example/1"])
    summ = summarize([{"verdict": v, "family": "f"} for v in ("live", "live", "dead", "uncertain", "legacy")])
    ok("summary counts measured = live + dead", (summ["measured"], summ["live"], summ["dead"], summ["uncertain"], summ["legacy"]) == (3, 2, 1, 1, 1) and "reason" not in summ)
    ok("an all-legacy sample has a reason and nothing measured", summarize([{"verdict": "legacy"}])["reason"] == "nothing measured: 0 uncertain, 1 of the retired tracked form")
    health = {"repos": [{"repo": "B"}, {"repo": "A"}, {"repo": "C"}, {"repo": "D"}]}
    ok("the order turns with the hour and covers every board", board_order(health, 0) == ["A", "B", "C", "D"] and board_order(health, 1) == ["D", "A", "B", "C"] and board_order(health, 2) == ["C", "D", "A", "B"])
    ok("no health artifact: no boards", board_order(None, 0) == [])
    links = {"A": [], "B": [{"url": "u"}], "C": None, "D": [{"url": "v"}]}
    ok("the walk reads the boards with links, steps past a curated one and names a failed read", walk_order(["A", "B", "D", "C"], lambda b: links[b]) == (["B", "D"], ["C"]))
    ok("the walk stops after two failed reads", walk_order(["C", "C", "B"], lambda b: links[b]) == ([], ["C", "C"]))
    ok("the walk takes k boards", walk_order(["A", "B", "D", "A", "B"], lambda b: links[b], k=2)[0] == ["B", "D"])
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
    run()
