#!/usr/bin/env python3
# CANONICAL: this jobs-data-2026 copy publishes the official artifact (data/out-aspect-status.json on R2, read through the zjp-data-proxy). Its Supabase Storage mirror ended 2026-12-23: no reader. The old workspace mirror stays tombstoned (2026-11-05): never resurrect it; session-side instruments read the artifact, they do not re-measure it.
"""
verify-out-aspect-status.py — OUT aspect-status VERIFIER (ASPECT_STATUS_CONTRACT.md, verified model).

Produces OUT's aspect-status as the RESULT of objective machine checks on live signals
(NOT self-report). CI-portable: uses repo-relative paths (.github/scripts/processing submodule),
gh-api (GH_TOKEN), and the zjp-data-proxy. Run from the jobs-data-2026 repo root.

The published set (since 2026-12-23, operator word on OUT-SCOPE-CLEANUP-1):
  data_quality -> dead-link rate, the sjd liveness guard, visa fill and undated rate
  readme_truth -> what a visitor sees on each board README: images, cover, month-age
    tokens, cross-promo links, description, and the header's cadence copy against the
    repo's last push
  liveness_canary -> the sjd artifact leg (rows of the feed active on the site)
  semantic_conformance -> gated legs 1+2 of the session monitor (RED on worsening; legs
    3/4 were informational and retired with the session monitor)
  asset_drift -> consumer assets equal the job-board-assets manifest, presence-RED
  discord_conformance -> posting latency/miss/repost/routing/verifier-liveness classes;
    MONITORING ONLY, never mutates posting
  apply_reach -> the share of the Apply links Discord and the boards printed over the last day
    that reach the employer (out-apply-reach.yml keeps the day of readings); RED under the
    floor on a pool at or above its minimum, "cannot know" under the minimum, and every line
    names the links the sampler could not read, by class; never a green zero
Retired 2026-12-27: security (INF's hourly Dependabot read has covered seven repos since
  2026-12-24; operator word 2026-12-23 on OUT-SCOPE-CLEANUP-1).
Retired 2026-12-23, none printed by the lane check and none acted on: verification,
  monitoring, performance, infrastructure, configuration, discoverability, documentation,
  change_mgmt. content_quality and coordination stay OMITTED (subjective).

Caveat (honest): data_quality reads the dead-link scan, which undercounts soft-404 and
IP-dependent dead links (TikTok); the real rate is higher than reported.
"""
import base64, hashlib, json, os, re, subprocess, urllib.request, urllib.parse, datetime, sys, time
from concurrent.futures import ThreadPoolExecutor

NOW = datetime.datetime.now(datetime.timezone.utc)
PROXY = "https://zjp-data-proxy.wild-queen-069e.workers.dev/data"
ORG = "zapplyjobs"
REGISTRY = ".github/scripts/processing/lib/board-registry.json"  # membership single source (OUT-BOARDLIST-SINGLE-SOURCE-1)

def gh_json(args, attempts=3):
    # Retry on transient gh-api failures (rate-limit/network) so a flaky call doesn't produce a
    # false aspect status. Legit empty output still returns None (rare for these endpoints).
    for a in range(attempts):
        try:
            out = subprocess.check_output(["gh"] + args, text=True, stderr=subprocess.DEVNULL, timeout=30)
            return json.loads(out) if out.strip() else None
        except Exception:
            if a < attempts - 1:
                time.sleep(2 * (a + 1))
    return None

def proxy_json(path):
    try:
        req = urllib.request.Request(f"{PROXY}/{path}", headers={"User-Agent": "out-aspect-verifier/1.0", "X-Proxy-Token": os.environ.get("DATA_PROXY_TOKEN", "")})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None

def guard_artifact():
    """sjd-liveness-guard.json: data-proxy first, R2-direct fallback. The proxy path
    whitelist is INF-owned and predates this artifact (D115: proxy 404s it), so CI
    reads it straight from the canonical R2 key when the proxy has not caught up."""
    g = proxy_json("sjd-liveness-guard.json")
    if g:
        return g
    try:
        import boto3
        s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"],
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")
        raw = s3.get_object(Bucket=os.environ["R2_BUCKET_NAME"], Key="data/sjd-liveness-guard.json")["Body"].read()
        return json.loads(raw)
    except Exception:
        return None


def c_data_quality():
    issues = []
    # 1. Dead-link rate (existing check)
    dl = proxy_json("dead-links.json")
    if not dl:
        issues.append(("warn", "dead-links.json unreachable"))
    else:
        checked = dl.get("total_checked", 0)
        # L3 scanner persists confirmed-dead tombstones across runs (rotation memory);
        # the gate measures PER-RUN findings, not accumulated memory.
        dead = dl.get("total_dead_fresh", dl.get("total_dead", 0))
        rate = dead / checked if checked else 1
        if rate >= 0.05: issues.append(("red", f"dead-link {rate*100:.1f}% ({dead}/{checked})"))
        elif rate >= 0.01: issues.append(("warn", f"dead-link {rate*100:.1f}% ({dead}/{checked})"))
    # 1b. Publish status — boards that failed to push. Catches the continue-on-error masking
    # (a failed board leaves the workflow GREEN; e.g. the IT GH_PAT 403 class). Absent artifact = cold start -> no issue.
    ps = proxy_json("publish-status.json")
    if ps:
        failed = ps.get("failed") or []
        if failed:
            issues.append(("red", f"boards failed to publish: {', '.join(failed)}"))
    # 2. Visa fill + undated rate from health check (catches enrichment failures across sampled repos)
    hc = proxy_json("out-health-check.json")
    if hc:
        for r in (hc.get("repos") or []):
            visa = r.get("readme_visa_pct")
            undated = r.get("readme_undated_pct")
            if visa is not None:
                repo_name = r.get("repo", "?")
                # Canada boards have NO visa column (US-H1B is meaningless for Canada-located jobs, D67) — skip the visa check for them
                if visa < 10 and not repo_name.startswith("Canada"): issues.append(("red", f"{repo_name} visa {visa}% (<10%)"))
                if undated is not None and undated > 80: issues.append(("red", f"{repo_name} undated {undated}% (>80%)"))
    # 3. Liveness agreement (family-closure checklist item 5, D115): the sjd build publishes
    # store-vs-store guard metrics (R2 data/sjd-liveness-guard.json). Staleness or a degraded
    # agreement means the two liveness stores (DB is_active vs served artifact) are drifting
    # again: the OUT-SJD-ARTIFACT-LIVENESS-DESYNC-1 class, previously invisible to checks.
    lg = guard_artifact()
    if not lg:
        issues.append(("warn", "sjd-liveness-guard.json unreachable (liveness agreement unmeasured)"))
    else:
        gen = lg.get("generated_at")
        try:
            dt = datetime.datetime.fromisoformat(str(gen).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            age_h = (NOW - dt).total_seconds() / 3600
            if age_h > 48:
                # The scoreboard's RED arm (OUT.md section 5, pillar 1, ratified 2026-12-12): a guard
                # two days old means the sjd build has been frozen for two days. This warned until
                # 2026-12-29 and check 40 pages REDs only, so nobody was told (OUT-AUDIT-SCOPE-1, F-31).
                issues.append(("red", f"liveness guard artifact stale ({age_h:.0f}h old, >48h)"))
            matched = lg.get("full_time_db_matched") or 0
            # OUT-AUDIT-SCOPE-1 D-1 (a) (operator word 2026-12-29): the site database's active flag
            # hides no full-time row, so the drop bands and the "DB-dead remaining" RED have nothing
            # left to count; the guard publishes the two counts instead (rows kept with a trusted
            # alive read, rows kept unread). The counts are a reading, not a bar: the gap they name
            # is the canary's line. An absent count is never printed as a zero.
            kept_alive = lg.get("full_time_db_inactive_kept_alive")
            kept_unread = lg.get("full_time_db_inactive_kept_unread")
            read = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (kept_alive, kept_unread))
            if age_h <= 48:
                if read:
                    issues.append(("ok", f"liveness guard armed: fresh {age_h:.1f}h, DB-inactive full-time rows kept "
                                         f"{int(kept_alive)} with an alive read, {int(kept_unread)} unread (of {matched} matched)"))
                else:
                    issues.append(("warn", f"liveness guard fresh {age_h:.1f}h but its two DB-inactive counts are unread (cannot know)"))
            v_status = lg.get("internship_verdicts_status")
            v_age = lg.get("internship_verdicts_age_h")
            if v_status is not None:
                # Both verdict arms are RED (operator word 2026-12-29, D-7 a): YELLOW has no
                # reader, and at 24 hours the internship gate is a day from failing open.
                if v_status != "active":
                    issues.append(("red", f"internship verdicts fail-open (status={v_status}, age={v_age}h — INF's verdict refresh, inf-intern-employer-verdicts.yml)"))
                elif isinstance(v_age, (int, float)) and not isinstance(v_age, bool) and v_age >= 24:
                    rem = max(0.0, 48.0 - float(v_age))
                    issues.append(("red", f"internship verdicts aging ({float(v_age):.1f}h/48h; {rem:.1f}h to fail-open — INF's verdict refresh, inf-intern-employer-verdicts.yml)"))
        except (TypeError, ValueError):
            issues.append(("warn", "liveness guard artifact has unreadable generated_at"))
    reds = [m for s, m in issues if s == "red"]
    warns = [m for s, m in issues if s == "warn"]
    if reds: status = "RED"
    elif warns: status = "YELLOW"
    else: status = "GREEN"
    evidence = "; ".join(m for _, m in issues) if issues else "dead-link + visa + undated all healthy"
    return status, f"{evidence}", "proxy:dead-links+health-check"

_CADENCE_STALE_RE = re.compile(r"\b(?<!not\s)updated\s+(daily|weekly|monthly)\b", re.I)
_CADENCE_FAST_RE = re.compile(r"\b(?<!not\s)updated\s+(every\s+\d+\s*(?:min|minute|minutes|hour|hours)|hourly)\b", re.I)

def check_cadence_copy(repo, body, repo_meta, is_pipeline, now_utc=None):
    """A board README's header must not claim a cadence its pushes contradict. Ported from
    the retired session sweep of 2026-12-23. Reads the header only (before
    the first table separator, at most 55 lines), ignores negated claims, and skips the
    freshness math when the repo metadata is missing. Returns (fails, warns)."""
    fails, warns = [], []
    header_lines = []
    for line in body.splitlines()[:55]:
        if re.match(r"^\|\s*[-:]+", line):
            break
        header_lines.append(line)
    header = "\n".join(header_lines)
    cleaned_header = re.sub(r"(?:\bnot\b|n't|\bnever\b)(?:\s+\w+)?\s+updated\b", "not_updated", header, flags=re.I)
    stale_claim = _CADENCE_STALE_RE.search(cleaned_header)
    fast_claim = _CADENCE_FAST_RE.search(cleaned_header)
    age_h = None
    pushed_at = (repo_meta or {}).get("pushed_at") if isinstance(repo_meta, dict) else None
    if pushed_at:
        try:
            ts = datetime.datetime.fromisoformat(pushed_at.replace("Z", "+00:00"))
            now = now_utc or NOW
            age_h = (now - ts).total_seconds() / 3600.0
        except ValueError:
            age_h = None
    if is_pipeline:
        if stale_claim:
            fails.append(f"cadence copy contradiction ('{stale_claim.group(0)}' on a ~10-minute pipeline board)")
        if fast_claim and age_h is not None:
            if age_h > 24.0:
                fails.append(f"cadence copy stale (claims '{fast_claim.group(0)}', last push {age_h:.1f}h ago)")
            elif age_h > 6.0:
                warns.append(f"cadence copy lagging (claims '{fast_claim.group(0)}', last push {age_h:.1f}h ago)")
    else:
        claim = fast_claim or stale_claim
        if claim and age_h is not None:
            limit_h = 48.0 if stale_claim and not fast_claim else 6.0
            if age_h > limit_h:
                warns.append(f"claims '{claim.group(0)}' (last push {age_h:.1f}h ago)")
    return fails, warns

def _registry_boards():
    # Consumer-board universe from the membership single source (OUT-BOARDLIST-SINGLE-SOURCE-1):
    # every non-infra registry entry carries render checks; class 'board' additionally gets
    # cover + cross-promo checks (curated/manual/community boards use their own heading
    # assets, D139 asset-vocabulary convention). A board swap edits the registry, not this.
    try:
        with open(REGISTRY) as f:
            reg = json.load(f)
        entries = reg.get("boards", reg.get("repos", []))
        return [(e["name"], e.get("class")) for e in entries if e.get("class") != "infra"]
    except Exception:
        return None

_TREE_MEMO = {}

def _repo_tree(repo):
    # Blob-sha map {path: sha} for one repo HEAD tree, memoized per run. Shared by
    # readme_truth (path existence) and asset_drift (sha equality) so an hourly run makes
    # ONE tree call per repo (~20 total) instead of one per check (430-call hazard if
    # asset_drift ever fetched per-target contents).
    if repo not in _TREE_MEMO:
        t = gh_json(["api", f"repos/{ORG}/{repo}/git/trees/HEAD?recursive=1"])
        _TREE_MEMO[repo] = ({e.get("path"): e.get("sha")
                             for e in (t.get("tree", []) if isinstance(t, dict) else [])
                             if e.get("type") == "blob"} if isinstance(t, dict) else None)
    return _TREE_MEMO[repo]

CANONICAL_LICENSE_SHA256 = "111a4662ff4570b79c3a5322b2ae99b03ac87d0537d58de2447689c8fe553a89"
CANONICAL_DATA_REUSE_SHA256 = "276f87531e0aa3ecfc1137220cd6aaa873a83120fc010da25f4e2878e56c90d4"
FORBIDDEN_LICENSE_TOKENS = (
    "including for commercial",
    "CC BY",
    "CC0",
    "MIT License",
    "hello@zapply.com",
    "We say yes more often than not",
)
_EXTRA_DOC_EXTS = (".md", ".txt", ".html", ".htm")
_DATA_REUSE_HEADING_RE = re.compile(r"^## Data & Reuse[ \t]*$", re.M)
_DATA_REUSE_END_RE = re.compile(r"\n(?:---[ \t]*(?:\n|$)|## )")

_SELFTEST_CANONICAL_LICENSE = (
    "Zapply Job Board Repository - All Rights Reserved (Personal Use Only)\n"
    "\n"
    "Copyright (c) 2025-2027 Zapply LLC (\"Zapply\"). All rights reserved.\n"
    "Effective Date: 2027-01-01\n"
    "\n"
    "1. Scope of Rights & What Zapply Claims\n"
    "This notice governs all original content authored or curated by Zapply in\n"
    "this repository published on or after the Effective Date, including original\n"
    "documentation, README prose, visual presentation, taxonomy, guide text,\n"
    "original commentary, and any protectable original selection, coordination,\n"
    "or arrangement (collectively, the \"Zapply Content\").\n"
    "\n"
    "Zapply makes no claim of ownership over:\n"
    "- underlying factual information about job openings (employer name, role\n"
    "  title, location, posted date, or outbound application URL); or\n"
    "- third-party employer job descriptions, trademarks, or logos, all of which\n"
    "  belong to their respective owners.\n"
    "\n"
    "2. No License Granted (No Commercial Use; No Competing Reuse)\n"
    "Except for the limited permissions in Sections 3 and 4, NO license or right\n"
    "is granted - expressly, by implication, or otherwise - to copy, reproduce,\n"
    "republish, mirror, syndicate, redistribute, modify, sell, create derivative\n"
    "works from, or use any Zapply Content for:\n"
    "- any commercial purpose (including paid products, subscriptions, lead\n"
    "  generation, SaaS platforms, ad-supported sites, recruiting services, or\n"
    "  data resale); or\n"
    "- any competing, mirrored, or third-party job board, aggregator, feed, or\n"
    "  dataset, whether commercial or non-commercial.\n"
    "\n"
    "This repository is NOT open source and is NOT licensed under MIT, Creative\n"
    "Commons, PolyForm, or any similar license.\n"
    "\n"
    "3. Personal Job-Search Use\n"
    "You may view this repository and use the links provided strictly for your\n"
    "own personal, non-commercial job search.\n"
    "\n"
    "4. GitHub Platform Rights\n"
    "Solely as required by GitHub's Terms of Service for publicly hosted\n"
    "repositories (Sections D.4 and D.5), GitHub and GitHub users receive only\n"
    "the limited on-platform rights to view, host, and fork this repository\n"
    "within GitHub's functionality. Zapply grants no separate AI-training,\n"
    "commercial, or off-GitHub mirroring or redistribution rights to any third\n"
    "party.\n"
    "\n"
    "5. Trademarks\n"
    "\"Zapply,\" the Zapply logo, and related branding are trademarks of Zapply\n"
    "LLC. Factual attribution when linking to this repository is permitted; using\n"
    "Zapply's name, logo, or branding to suggest affiliation, sponsorship, or\n"
    "endorsement requires prior written permission.\n"
    "\n"
    "6. Estimates, Third-Party Links & Disclaimers\n"
    "Automated or estimated enrichment fields (such as level, domain, work mode,\n"
    "visa sponsorship, or skill tags) and outbound links are provided \"AS IS,\"\n"
    "WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED. Always verify job details\n"
    "on the employer's official posting.\n"
    "\n"
    "7. Inquiries, Corrections & Takedowns\n"
    "- Written permission inquiries (no license is implied): support@zapply.jobs\n"
    "  (or open a GitHub issue in this repository).\n"
    "- Employer listing corrections, trademark notices, or copyright/DMCA\n"
    "  notices: admin@zapply.jobs (per organization SECURITY.md).\n"
    "\n"
    "8. Reservation of Rights\n"
    "Zapply reserves all rights not expressly granted here and may modify these\n"
    "terms or restrict future repository access at any time.\n"
    "\n"
    "------------------------------------------------------------------------\n"
    "HISTORICAL NOTICE (NON-OPERATIVE - SUPERSEDED GOING FORWARD)\n"
    "This Effective Date update applies prospectively only and does not revoke\n"
    "any irrevocable rights already granted for copies lawfully obtained from\n"
    "earlier git commits:\n"
    "- Commits before 2026-10-06 (seven flagship boards; prior baseline commit\n"
    "  pinned in git history) carried CC BY-NC-SA 4.0.\n"
    "- Commits from 2026-10-06 through 2027-01-01 carried a superseded README\n"
    "  \"Data & Reuse\" notice (preserved in git history).\n"
    "- Prior notices referencing the retired zapply.com domain are inactive;\n"
    "  inquiries regarding copies from prior commits go to support@zapply.jobs.\n"
    "------------------------------------------------------------------------\n"
)

_SELFTEST_CANONICAL_DATA_REUSE = (
    "## Data & Reuse\n"
    "\n"
    "**All rights reserved - personal job-search use only.** See [`LICENSE`](./LICENSE) for full terms (effective `2027-01-01`).\n"
    "\n"
    "- **Allowed:** Viewing this board and applying through the linked postings for your own personal, non-commercial job search (plus GitHub's standard on-platform viewing/forking under GitHub ToS §§D.4-D.5).\n"
    "- **Not licensed:** Commercial reuse, republishing, mirroring, or syndicating Zapply's original text or curated board content into any other job board, aggregator, feed, or product (commercial or free) is not authorized.\n"
    "- **Third-party listings & facts:** Underlying job facts belong to no one exclusively; employer job titles, descriptions, logos, and trademarks belong to their respective owners. Always confirm details on the employer's official page.\n"
    "- **Estimated fields:** Automated tags (level, visa, skills, work mode) are provided **as-is** without warranty.\n"
    "- **Trademarks & contact:** Factual attribution when linking is fine; do not use Zapply's logo or imply endorsement without written permission. Prior git commits carried superseded terms (preserved in git history). Inquiries: open an issue or email `support@zapply.jobs`."
)


def _extra_doc_paths(tree_files):
    """Return sorted repo-relative paths of .md/.txt/.html/.htm docs excluding README.md, LICENSE, and llms.txt."""
    out = []
    for p in sorted(tree_files):
        base = p.rsplit("/", 1)[-1]
        if p in ("README.md", "LICENSE") or base.lower() == "llms.txt":
            continue
        if base.lower().endswith(_EXTRA_DOC_EXTS):
            out.append(p)
    return out


def _decode_gh_content(d):
    """Decode GitHub Contents API base64 payload to exact bytes (preserving trailing newlines)."""
    if not isinstance(d, dict) or "content" not in d:
        return None
    raw_b64 = d.get("content")
    if raw_b64 is None:
        return None
    if raw_b64 == "" and (d.get("size") or 0) > 0:
        return None
    try:
        return base64.b64decode(raw_b64)
    except Exception:
        return None


def _find_forbidden_tokens(text):
    lower = text.lower()
    return [tok for tok in FORBIDDEN_LICENSE_TOKENS if tok.lower() in lower]


def check_license_compliance(repo, readme_body, tree_files, license_bytes, extra_docs=None):
    """DEC-2027-01-01-LEGAL-BOARD-LICENSE two-layer fail-closed enforcement:
    Layer 1: exact SHA-256 pins on LICENSE (LF-normalized) and the README '## Data & Reuse'
      section (exact heading to next '---' / '## ' / EOF, LF-normalized .strip(), appearing once).
    Layer 2: forbidden-token scan OUTSIDE pinned blocks (README remainder + extra .md/.txt/.html/.htm
      docs, NEVER scanning LICENSE) plus fail on any llms.txt anywhere in the repo tree.
    Returns list of failure strings (empty list = PASS)."""
    fails = []
    if tree_files is None:
        fails.append("repo tree unreadable (license compliance unmeasured)")
        tree_set = set()
    else:
        tree_set = set(tree_files)

    # Layer 1a: LICENSE exact SHA-256 pin (fail-closed)
    if "LICENSE" not in tree_set or license_bytes is None:
        fails.append("LICENSE missing/unreadable")
    else:
        raw_lic = license_bytes.encode("utf-8") if isinstance(license_bytes, str) else license_bytes
        lic_sha = hashlib.sha256(raw_lic.replace(b"\r\n", b"\n")).hexdigest()
        if lic_sha != CANONICAL_LICENSE_SHA256:
            fails.append(f"LICENSE SHA-256 drift (got {lic_sha[:12]}, expected {CANONICAL_LICENSE_SHA256[:12]})")

    # Layer 1b: README '## Data & Reuse' exact SHA-256 pin (fail-closed)
    norm = (readme_body or "").replace("\r\n", "\n")
    matches = list(_DATA_REUSE_HEADING_RE.finditer(norm))
    pinned_span = None
    if len(matches) == 0:
        fails.append("## Data & Reuse section missing")
    elif len(matches) > 1:
        fails.append(f"## Data & Reuse section appears {len(matches)} times (expected 1)")
    else:
        m = matches[0]
        end_m = _DATA_REUSE_END_RE.search(norm, m.end())
        end = end_m.start() if end_m else len(norm)
        pinned_span = (m.start(), end)
        block = norm[m.start():end].strip()
        dr_sha = hashlib.sha256(block.encode("utf-8")).hexdigest()
        if dr_sha != CANONICAL_DATA_REUSE_SHA256:
            fails.append(f"## Data & Reuse SHA-256 drift (got {dr_sha[:12]}, expected {CANONICAL_DATA_REUSE_SHA256[:12]})")

    # Layer 2a: no llms.txt anywhere in repo tree
    llms_paths = sorted(p for p in tree_set if p.rsplit("/", 1)[-1].lower() == "llms.txt")
    if llms_paths:
        fails.append(f"unexpected llms.txt present ({', '.join(llms_paths[:4])})")

    # Layer 2b: forbidden-token scan on README outside the pinned '## Data & Reuse' span
    remainder = (norm[:pinned_span[0]] + "\n" + norm[pinned_span[1]:]) if pinned_span is not None else norm
    readme_hits = _find_forbidden_tokens(remainder)
    if readme_hits:
        fails.append(f"forbidden license token(s) in README outside Data & Reuse: {', '.join(readme_hits)}")

    # Layer 2c: forbidden-token scan on extra docs (.md/.txt/.html/.htm), NEVER LICENSE or README.md
    doc_paths = set(_extra_doc_paths(tree_set))
    if isinstance(extra_docs, dict):
        for p in extra_docs:
            base = p.rsplit("/", 1)[-1]
            if p not in ("LICENSE", "README.md") and base.lower() != "llms.txt":
                doc_paths.add(p)
    for p in sorted(doc_paths):
        if not isinstance(extra_docs, dict) or p not in extra_docs or extra_docs[p] is None:
            fails.append(f"extra doc unreadable: {p}")
            continue
        val = extra_docs[p]
        text = val.decode("utf-8", "replace") if isinstance(val, bytes) else val
        hits = _find_forbidden_tokens(text)
        if hits:
            fails.append(f"forbidden license token(s) in {p}: {', '.join(hits)}")

    return fails


def run_self_test():
    """Offline planted-drift self-test proving Layer 1, Layer 2, and canonical LICENSE positive control."""
    lic_bytes = _SELFTEST_CANONICAL_LICENSE.encode("utf-8")
    assert "MIT" in _SELFTEST_CANONICAL_LICENSE and "CC BY-NC-SA 4.0" in _SELFTEST_CANONICAL_LICENSE
    assert hashlib.sha256(lic_bytes).hexdigest() == CANONICAL_LICENSE_SHA256
    assert hashlib.sha256(_SELFTEST_CANONICAL_DATA_REUSE.strip().encode("utf-8")).hexdigest() == CANONICAL_DATA_REUSE_SHA256

    base_readme = "# Sample Board\n\nUpdated every 10 minutes.\n\n---\n\n" + _SELFTEST_CANONICAL_DATA_REUSE + "\n"
    base_tree = {"README.md", "LICENSE", "images/covers/cover.png", "CONTRIBUTING.md"}
    base_extra = {"CONTRIBUTING.md": "Open an issue or email support@zapply.jobs.\n"}

    # Positive control: canonical LICENSE (containing 'MIT' and 'CC BY-NC-SA 4.0') + canonical Data & Reuse PASS
    res = check_license_compliance("sample", base_readme, base_tree, lic_bytes, extra_docs=base_extra)
    assert res == [], f"positive control failed: {res}"

    # Positive control: CRLF normalization + section bounded by '---' or '## '
    crlf_readme = (base_readme + "\n---\n\n## More Info\nPlain text.\n").replace("\n", "\r\n")
    res = check_license_compliance("sample", crlf_readme, base_tree, lic_bytes.replace(b"\n", b"\r\n"), extra_docs=base_extra)
    assert res == [], f"CRLF positive control failed: {res}"

    # Layer 1 planted drift: 1-byte LICENSE mutation
    res = check_license_compliance("sample", base_readme, base_tree, lic_bytes[:-1], extra_docs=base_extra)
    assert any("LICENSE SHA-256 drift" in m for m in res), f"1-byte LICENSE drift missed: {res}"

    # Layer 1 planted drift: missing LICENSE
    res = check_license_compliance("sample", base_readme, base_tree - {"LICENSE"}, None, extra_docs=base_extra)
    assert any("LICENSE missing/unreadable" in m for m in res), f"missing LICENSE missed: {res}"

    # Layer 1 planted drift: 1-byte Data & Reuse mutation
    drifted_readme = base_readme.replace("support@zapply.jobs", "support@zapply.jobz")
    res = check_license_compliance("sample", drifted_readme, base_tree, lic_bytes, extra_docs=base_extra)
    assert any("## Data & Reuse SHA-256 drift" in m for m in res), f"1-byte Data & Reuse drift missed: {res}"

    # Layer 2 planted drift: forbidden token outside pinned blocks in README
    poisoned_readme = "# Board\n\nFree to use, including for commercial purposes!\n\n" + _SELFTEST_CANONICAL_DATA_REUSE + "\n"
    res = check_license_compliance("sample", poisoned_readme, base_tree, lic_bytes, extra_docs=base_extra)
    assert any("including for commercial" in m for m in res), f"forbidden README token missed: {res}"

    # Layer 2 planted drift: unexpected llms.txt
    res = check_license_compliance("sample", base_readme, base_tree | {"llms.txt"}, lic_bytes, extra_docs=base_extra)
    assert any("unexpected llms.txt present" in m for m in res), f"llms.txt missed: {res}"

    # Layer 2 planted drift: forbidden token in extra doc + fail-closed unreadable extra doc
    res = check_license_compliance("sample", base_readme, base_tree, lic_bytes, extra_docs={"CONTRIBUTING.md": "Released under MIT License."})
    assert any("MIT License" in m and "CONTRIBUTING.md" in m for m in res), f"extra doc token missed: {res}"
    res = check_license_compliance("sample", base_readme, base_tree, lic_bytes, extra_docs={"CONTRIBUTING.md": None})
    assert any("extra doc unreadable: CONTRIBUTING.md" in m for m in res), f"unreadable extra doc missed: {res}"

    print("verify-out-aspect-status --self-test: PASS (9/9 Layer 1 SHA-256 pin, Layer 2 forbidden-token/llms.txt/extra-doc & canonical LICENSE positive-control assertions)")


def _truth_one(repo, is_pipeline, pipeline_names):
    fails, warns = [], []
    d = gh_json(["api", f"repos/{ORG}/{repo}/contents/README.md"])
    raw_readme = _decode_gh_content(d)
    if raw_readme is None:
        return ["README unreadable"], []
    body = raw_readme.decode("utf-8", "replace")
    tree_map = _repo_tree(repo)
    files = set(tree_map) if isinstance(tree_map, dict) else set()
    srcs = re.findall(r'<img[^>]*?src="([^"]+)"', body) + re.findall(r'!\[[^\]]*\]\(([^)]+\.png)\)', body)
    broken = sorted({s for s in srcs if not s.startswith("http") and s not in files})
    if broken:
        fails.append(f"broken image refs: {', '.join(broken[:4])}")
    if is_pipeline and "images/covers/cover.png" not in files:
        fails.append("cover missing at images/covers/cover.png")
    bad = re.findall(r"\b(\d{2,})mo\b", body)
    if bad:
        fails.append(f"broken month-age tokens: {', '.join(sorted(set(bad))[:4])}")
    if is_pipeline:
        targets = set(re.findall(r"github\.com/%s/([A-Za-z0-9-]+)" % ORG, body))
        missing = [b for b in pipeline_names if b != repo and b not in targets]
        if missing:
            fails.append(f"cross-promo missing: {', '.join(missing[:4])}")
    if isinstance(tree_map, dict):
        lic_bytes = None
        if "LICENSE" in files:
            lic_d = gh_json(["api", f"repos/{ORG}/{repo}/contents/LICENSE"])
            lic_bytes = _decode_gh_content(lic_d)
        extra_docs = {}
        for p in _extra_doc_paths(files):
            ed = gh_json(["api", f"repos/{ORG}/{repo}/contents/{urllib.parse.quote(p, safe='/')}"])
            raw_doc = _decode_gh_content(ed)
            extra_docs[p] = raw_doc.decode("utf-8", "replace") if raw_doc is not None else None
        fails += check_license_compliance(repo, body, files, lic_bytes, extra_docs=extra_docs)
    else:
        fails += check_license_compliance(repo, body, None, None, extra_docs=None)
    desc = gh_json(["api", f"repos/{ORG}/{repo}"])
    if not ((desc or {}).get("description") or "").strip():
        warns.append("description empty (SEO/link-preview)")
    f, w = check_cadence_copy(repo, body, desc if isinstance(desc, dict) else None, is_pipeline)
    fails += f
    warns += w
    return fails, warns

def c_readme_truth():
    # Ported from the retired session sweep (2026-12-23) -> CI hourly.
    # Catches the "looks broken to a visitor" class the day it happens, not at the next
    # session touch: images, cover, month-age tokens, cross-promo links, description, and
    # the header's cadence copy against the repo's last push. Asset drift is c_asset_drift.
    # gh api failure -> README unreadable -> FAIL: an unreadable README is exactly the
    # visitor-visible subject of this aspect; gh_json's 3-attempt retry guards flake.
    universe = _registry_boards()
    if universe is None:
        return "YELLOW", "board-registry.json unreadable in processing submodule", "fs:board-registry"
    pipeline = [n for n, c in universe if c == "board"]
    fails, warns = [], []
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda x: _truth_one(x[0], x[1] == "board", pipeline), universe))
    for (repo, _cls), (f, w) in zip(universe, results):
        fails += [f"{repo}: {m}" for m in f]
        warns += [f"{repo}: {m}" for m in w]
    status = "RED" if fails else ("YELLOW" if warns else "GREEN")
    det = "; ".join((fails + warns)[:4])
    return status, f"{len(universe)} boards checked, {len(fails)} FAIL, {len(warns)} WARN" + (f": {det}" if det else ""), "gh-api:readme-truth"

def c_asset_drift():
    # PHASE2 leg-2 (D148 port; design verdict Phase2Judge 2026-11-10): the unported check #6 of
    # retired session sweep - sha-equality of every job-board-assets MANIFEST.json-declared
    # target against the asset canon. Presence-based instant-RED (NOT the leg-1 worsening class):
    # drift is binary and each instance is visitor-visible breakage (broken covers/listings
    # banners on live boards). Canon shas come from the manifest's own git_blob_sha field
    # (content-addressed, repo-independent) - one manifest call + one memoized tree call per
    # target repo; no local hashing, no clone (the session script hashed clone bytes; deriving
    # from remote trees removes the D146 stale-clone citation hazard class). The manifest lives
    # in the PRIVATE zapplyjobs/job-board-assets repo; the workflow's GH_TOKEN (secrets.GH_PAT)
    # reads it - sync.yml reads the same repo with the same secret. Failure tiers: manifest or
    # any target tree unreadable after gh_json's 3-attempt retry -> RED unmeasured (fail-closed,
    # transient gh flake must never read as drift); a canon push completes before sync.yml lands
    # -> possible 1-hour transient RED that self-heals next run (writer: job-board-assets
    # sync.yml, on push).
    d = gh_json(["api", f"repos/{ORG}/job-board-assets/contents/MANIFEST.json"])
    if not isinstance(d, dict) or not d.get("content"):
        return "RED", f"unmeasured: MANIFEST.json unreadable (gh api after retries) - drift check degraded", "gh-api:job-board-assets"
    try:
        manifest = json.loads(base64.b64decode(d["content"]).decode("utf-8", "replace"))
    except Exception as e:
        return "RED", f"unmeasured: MANIFEST.json unparseable ({str(e)[:80]})", "gh-api:job-board-assets"
    assets = manifest.get("assets") if isinstance(manifest, dict) else None
    if not isinstance(assets, list) or not assets:
        return "RED", "unmeasured: manifest carries no assets array", "gh-api:job-board-assets"
    drifts, unreadable, checked = [], [], 0
    for a in assets:
        canon_sha = a.get("git_blob_sha")
        for t in a.get("targets", []) if isinstance(a, dict) else []:
            repo = (t.get("repo") or "").removeprefix(f"{ORG}/")
            path = t.get("path")
            if not repo or not path or not canon_sha:
                continue
            tree = _repo_tree(repo)
            if not isinstance(tree, dict):
                unreadable.append(f"{repo} (tree)")
                continue
            checked += 1
            if tree.get(path) != canon_sha:
                drifts.append(f"{repo}:{path}")
    if unreadable:
        return "RED", f"unmeasured: target trees unreadable after retries: {'; '.join(unreadable[:3])}", "gh-api:trees"
    if drifts:
        return "RED", f"{len(drifts)} drifted target(s) of {checked}: {'; '.join(drifts[:4])}", "gh-api:manifest+trees"
    return "GREEN", f"{checked} manifest targets sha-match canon ({len(assets)} assets)", "gh-api:manifest+trees"

def _fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "out-aspect-verifier/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

def _stride(ids, n):
    ids = sorted(set(ids))
    return ids[::max(1, len(ids) // n)][:n] if ids else []

def _r2_json(key):
    try:
        import boto3
        s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"],
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")
        return json.loads(s3.get_object(Bucket=os.environ["R2_BUCKET_NAME"], Key=key)["Body"].read().decode("utf-8", "replace"))
    except Exception:
        return None

def _supabase_live(ids):
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        return None
    q = urllib.parse.quote(",".join('"%s"' % i for i in ids), safe="")
    req = urllib.request.Request(
        f"{url}/rest/v1/jobs?select=source_id,is_active&source=eq.GITHUB&source_id=in.({q})",
        headers={"apikey": key, "Authorization": f"Bearer {key}", "User-Agent": "out-aspect-verifier/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rows = json.loads(r.read().decode("utf-8"))
    lookup = {}
    for row in rows if isinstance(rows, list) else []:
        sid = row.get("source_id")
        if sid:
            lookup[sid] = lookup.get(sid, False) or bool(row.get("is_active"))
    return lookup

THRESHOLDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out-canary-thresholds.json")
_THRESHOLDS_DEFAULT = {
    "known_gap_floor": 0.90, "escalation_class": "yellow", "history_depth": 72,
    "apply_reach": {"floor": 0.90, "window_h": 24, "min_pool": {"discord": 40, "boards": 120}, "max_age_min": 150}}

def _out_thresholds():
    """One versioned JSON for every constant the operator words for OUT (the canary's since the
    D163 re-anchor; apply_reach's since 2026-12-27): the hourly verifier reads it verbatim.
    Operator word -> JSON edit -> the verifier re-points; no code change. The defaults below
    mirror the file and stand in only when a section is unreadable, which the evidence then says."""
    t = dict(_THRESHOLDS_DEFAULT)
    try:
        with open(THRESHOLDS_FILE) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            t.update(loaded)
    except Exception:
        pass
    t["apply_reach"] = _apply_reach_th(t)
    return t

def _apply_reach_th(th=None):
    """The apply_reach section, whole: the file's when th is None, else the given section over the
    defaults, so a partial or unreadable section still judges on the standing numbers."""
    base = _THRESHOLDS_DEFAULT["apply_reach"]
    given = (_out_thresholds() if th is None else th).get("apply_reach")
    given = given if isinstance(given, dict) else {}
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    ar = {**base, **{k: v for k, v in given.items() if k != "min_pool" and number(v)}}
    mp = given.get("min_pool") if isinstance(given.get("min_pool"), dict) else {}
    ar["min_pool"] = {**base["min_pool"], **{k: v for k, v in mp.items() if number(v)}}
    return ar

def _canary_thresholds():
    return _out_thresholds()

def _posting_key(row):
    """Canonical posting identity for deduplicating missing sampled IDs: pool fingerprint
    when present, else normalized (company, title, url) when a real apply link exists,
    else raw id so unrelated jobs without links never collapse."""
    fp = row.get("fingerprint") or row.get("pool_fingerprint")
    if fp:
        return ("fp", str(fp))
    url = (row.get("applyLink") or row.get("apply_url") or row.get("url") or "").strip()
    if not url or url == "#":
        return ("id", row.get("id"))
    company = (row.get("company") or row.get("company_name") or "").strip().lower()
    title = (row.get("role") or row.get("title") or "").strip().lower()
    return ("ctu", company, title, url)


def score_liveness(canary, lookup, th, posting_keys=None):
    """Pure scoring core (the D163 re-anchor bundle; pinned by LivenessCanaryAfterRetirementTest
    in this folder, gate-wired). Returns (reds, parts, scores, detail) where
    detail[name] = {live, known, missing, missing_postings, frac}. Alarm law (operator word 2026-11-14): RED iff a
    surface reads below alarm_floor OR a surface misses >= missing_fire sampled ids (the
    missing_from_jobs removal signature: quiet baseline 0-1, fire >=4). Under known_gap_floor
    (0.90, the operator's bar for this surface) a reading carries a note that names the gap
    (operator word 2026-12-29, D-3 b); the old accepted band and the rider_threshold constant
    gated nothing and left the file the same day. alarm_floor 0.60 stands until the dev fix's
    wake, then 0.85 (out-canary-thresholds.json, the only home of these constants; data, never code)."""
    alarm_floor = th.get("alarm_floor", 0.60)
    missing_fire = th.get("missing_fire", 4)
    known_gap_floor = th.get("known_gap_floor", 0.90)
    reds, parts, scores, detail = [], [], {}, {}
    for name, sampled, total, err in canary:
        if err:
            reds.append(f"{name} source-fail ({err})")
            continue
        known = [i for i in sampled if i in lookup]
        live = sum(1 for i in known if lookup[i])
        frac = (live / len(known)) if known else None
        if frac is None or len(known) < 5:
            reds.append(f"{name} insufficient sample (found {len(known)}/{len(sampled)})")
            continue
        missing_ids = [i for i in sampled if i not in lookup]
        missing = len(sampled) - len(known)
        if posting_keys:
            missing_postings = len({posting_keys.get(i, ("id", i)) for i in missing_ids})
        else:
            missing_postings = len(set(missing_ids))
        detail[name] = {
            "live": live,
            "known": len(known),
            "missing": missing,
            "missing_postings": missing_postings,
            "frac": frac,
        }
        under = frac < known_gap_floor
        parts.append(f"{name} {frac:.2f} ({live}/{len(known)}, missing {missing}"
                     + (f", under {known_gap_floor:.2f}: a known gap not health (dev list items 21 and 28)" if under else "")
                     + f") [missing_postings {missing_postings}]")
        scores[name] = frac
        if frac < alarm_floor:
            reds.append(f"{name} {frac:.2f} below alarm floor {alarm_floor}")
        if missing >= missing_fire:
            reds.append(f"{name} removal-signature (missing {missing} >= fire {missing_fire})")
    return reds, parts, scores, detail


def zombie_candidates(sampled_ids, lookup, dead_repos):
    """One-line zombie side-car (operator word 2026-11-14; the founding 09-14 class): a job the
    boards render, the DB keeps active, and the nightly scan reports dead (dead-links.json
    'repo' field IS the source id - D163 fixture-verified). Candidate evidence only: session
    adjudication (class yellow, never pages)."""
    return sorted(i for i in sampled_ids if lookup.get(i) and i in dead_repos)


def c_liveness_canary():
    # Ported rider (session out-liveness-canary.sh ran weekly) -> CI hourly. Re-anchored per the
    # operator word 2026-11-14 (D163): the alarm boundary lives BELOW the accepted baseline band
    # (out-canary-thresholds.json alarm_floor), the missing_from_jobs removal signature fires
    # the alarm, and the zombie class gets its own candidate side-car below.
    # Accepted-band readings stay off the alarm channel (D116 disposals). No YELLOW band is
    # added (D146: permanent false-alarm color).
    # RETIRED 2026-12-20 (operator word, RULINGS.md 2026-12-20 OUT, OUT-CRISISFACTS-CANARY-1):
    # the two README legs (ngj_readme, healthcare_readme) and the hc-floor watch that rode on
    # the healthcare one. They sampled wrapped zapply.jobs/l/d/<id> links against the site's
    # job table; no GitHub board prints a wrapped link any more (US since 2026-12-18, Canada
    # and Spain since 2026-12-12), so both legs read 0/0 and RED from 2026-12-18 06:03Z and
    # could never reset. One leg stays: the sjd artifact's rows active on the site.
    canary = []
    posting_keys = {}
    TH = _canary_thresholds()
    try:
        art = _r2_json("data/sjd-jobs.json")
        if art is None:
            raise RuntimeError("R2 read failed")
        rows = art.get("jobs", art.get("data", [])) if isinstance(art, dict) else art
        for r in rows:
            if isinstance(r, dict) and r.get("id"):
                posting_keys[r["id"]] = _posting_key(r)
        ids = [r.get("id") for r in rows if isinstance(r, dict) and r.get("id")]
        canary.append(("sjd_artifact", _stride(ids, 60), len(set(ids)), None))
    except Exception as e:
        canary.append(("sjd_artifact", [], 0, str(e)[:120]))
    all_ids = sorted({i for _, s, _, _ in canary for i in s})
    lookup = _supabase_live(all_ids) if all_ids else {}
    if lookup is None:
        return "YELLOW", "SUPABASE_URL/SERVICE_ROLE_KEY unavailable to verifier step (canary unmeasured)", "supabase-rest"
    reds, parts, scores, detail = score_liveness(canary, lookup, TH, posting_keys=posting_keys)
    if "alarm_floor" not in TH:
        # D163: silent-default fallback class - the crypt-filtered JSON is unreadable in this
        # environment (CI without transcrypt unlock). Observable in evidence, never silent.
        parts.append("thresholds: built-in defaults (canary JSON unreadable here)")
    # Zombie side-car inputs: dead-links.json is the nightly scan's real store (checked
    # universe ~8.5k); its 'repo' field is the source id (D163 live-verified: exact joins
    # against the sjd id universe). The alive-hold store (scan-verdicts.json) is URL-keyed
    # and records alive verdicts only - source ids cannot join against it, so absence there
    # proves nothing and it is NOT the side-car input.
    dead = _r2_json("data/dead-links.json")
    dead_repos = ({e.get("repo") for e in (dead or {}).get("dead_links", []) if isinstance(e, dict)}
                  if isinstance(dead, dict) else set())
    zombies = zombie_candidates(all_ids, lookup, dead_repos) if dead_repos else []
    status = "RED" if reds else "GREEN"
    ev = "; ".join(parts) if parts else "no surface scored"
    if reds:
        ev = "; ".join(reds[:3]) + (" | " + ev if ev else "")

    # Rolling intraday history of the scores (D148 port), published in rider_state for the next
    # session and the sweep's rider legs. AMENDED 11-14 (D163, operator word on the semantics
    # verdict): the re-anchor bundle is LANDED LAW - alarm_floor + missing_fire + the zombie
    # side-car above. Its classes stay session adjudication, so they never color this aspect
    # (no YELLOW band: D146 disposed that as a permanent false-alarm color).
    entry = {"ts": NOW.isoformat(), **{k: (round(v, 4) if isinstance(v, float) else None)
                                       for k, v in scores.items()}}
    prev_rider = (proxy_json("out-aspect-status.json") or _r2_json("data/out-aspect-status.json")
                  or {}).get("rider_state", {}).get("liveness_canary", {})
    prev_hist = prev_rider.get("history") or []
    hist = (prev_hist + [entry])[-TH["history_depth"]:]
    _RIDER_STATE["liveness_canary"] = {
        "generated_at": NOW.isoformat(),
        "scores": {k: round(v, 4) for k, v in scores.items()},
        "alarm_floor": TH.get("alarm_floor"),
        "zombie_sidecar": {"candidates": zombies[:10], "checked": len(all_ids),
                           "dead_store": bool(dead_repos), "class": "yellow"},
        "history": hist,
        "history_baseline_reset": prev_hist == [],
    }
    if zombies:
        ev += (f" | zombie side-car candidates {len(zombies)} (DB-active + rendered + scan-dead; "
               f"class yellow: session adjudication, not a page)")
    return status, ev, "supabase-rest+R2"

# ── semantic_conformance (the session monitor's port; legs 1+2 are CI's since 2026-11) ──
# CI owns legs 1+2 of the visa-label conformance check (the monitor's legs 3/4 and its judgment
# disposals retired with it on 2026-12-23). RED on WORSENING, not presence: leg-2 has been
# non-zero since 10-18 (the fix is the dev team's: the one dev-team file, items 6 and 7), so
# usefully. Trigger: deduped leg-2 RATE, 2-strike ceiling, like-for-like denominator guard,
# era-aware zero-tolerance (resumes the session script's own gate law once the defect clears).
# Leg-1 (OUT-side artifact) is judged by ROW across readings, not by count in one reading
# (OUT-SEMCONF-LEG1-PROPWINDOW-2; the policy sits at _conformance_verdict). Constants are
# provisional; recalibrate on hourly rider_state (the ring is capped at history_depth).
# Sampling is LCG-seed-identical to the session script (20260830) for
# reproducibility; comparability across runs comes from the like-for-like denominator gate,
# not from identical draws (artifact arrays churn hourly).
_CONF = {"sample": 400, "companies": 150, "min_matched": 60, "ceiling": 0.25,
         "l4l": 0.20, "degrade_share": 0.20, "budget_s": 240,
         "landing": "https://zapply.jobs/api/jobs",
         # Owner is a durable surface (module, lane, the one dev-team file), never a task row: task rows close.
         "owner": {"module": "OUT", "lane": "visa signal conformance (leg-2 landing labels)",
                  "fix_owner": "dev team (DEV_TEAM_LIST_file_2026-12-08.md items 6-7)"}}
# Discord conformance thresholds (D148; contract SLA "within ~15 min of pool update" now
# measured - the soft contract number is codified here, flagged for the operator's quarterly
# threshold-audit visibility and the 11-16 decision pass; measurement only, no behavior change).
_DISCORD = {"late_min": 15, "very_late_min": 45, "miss_min": 90,
            "artifact_stale_warn_min": 60, "artifact_stale_red_min": 180,
            "runs_post": 110, "runs_fetch": 130, "receipt_stride_h": 6}
_CONF_TO_SJD = {"job_sponsor": "sponsor", "company_sponsor": "possible", "none": "none"}
# Timing-class owner label for discord_conformance (lead word 2026-11-25: the evidence carried
# no owner, so the check-40 alert family pinned every posting stall on OUT). The fetch wave is
# AGG's (its wall bar is pipeline-alert check-13 "aggregator runtime"); fetch runs that were
# CANCELLED surface in INF's pipeline-alert check-28 "aggregator cancel rate". Evidence-only:
# no verdict change. Appended only when a LATE / VERY-LATE / MISS class actually fires; if the
# wave itself is healthy the residual owner is the OUT poster.
_DISCORD_OWNER_TIMING = ("AGG fetch wave (fetch-jobs wall: pipeline-alert check-13 aggregator runtime); "
                         "cancelled fetch runs: INF (pipeline-alert check-28 aggregator cancel rate); "
                         "if the fetch wave is healthy, the OUT poster (post-to-discord)")
# Leg-1 policy + payload constants (OUT-SEMCONF-LEG1-PROPWINDOW-2). persist_min: persistence
# is judged only against a previous reading at least this many minutes old, so a push-triggered
# or dispatched run minutes beside the hourly one is not "the next hourly reading". ids_cap
# bounds the PUBLISHED id list only; the re-test reads the uncapped set (leg1_retest_ids), so a
# persisting fault outside the cap cannot wait an extra reading. history_depth caps the
# rider_state ring (hourly readings).
_CONF_LEG1 = {"ids_cap": 50, "history_depth": 72, "persist_min": 30}
_SJD_MEMO = []
_RIDER_STATE = {}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

def _sjd_artifact():
    if not _SJD_MEMO:
        art = _r2_json("data/sjd-jobs.json")
        if art is not None:
            _SJD_MEMO.append(art)
    return _SJD_MEMO[0] if _SJD_MEMO else None

def _r2_json_or_jsonl(key):
    """enriched_jobs.json is newline-delimited JSONL (AGG pool dump), not one JSON
    document - json.loads whole-body fails with 'Extra data' (found live 11-06, T2).
    Try whole-document first, then per-line parse."""
    raw = _r2_json(key)
    if raw is not None:
        return raw
    try:
        import boto3
        s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"],
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")
        body = s3.get_object(Bucket=os.environ["R2_BUCKET_NAME"], Key=key)["Body"].read().decode("utf-8", "replace")
        rows = []
        for line in body.split("\n"):
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows or None
    except Exception:
        return None

def _conf_lcg():
    s = 20260830
    while True:
        s = (s * 1664525 + 1013904223) & 0xFFFFFFFF
        yield s / 4294967296.0

def _conf_pick(rng, arr, k):
    out = []
    n = len(arr)
    for i in range(n):
        if len(out) >= k:
            break
        if next(rng) < (k - len(out)) / (n - i):
            out.append(arr[i])
    return out

def _conf_resolve_ids(ids):
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        raise RuntimeError("supabase env unavailable")
    m = {}
    uuids = [i for i in ids if _UUID_RE.match(i)]
    for i in ids:
        if not _UUID_RE.match(i):
            m[i] = i
    for j in range(0, len(uuids), 50):
        chunk = uuids[j:j + 50]
        u = f"{url}/rest/v1/jobs?select=job_id,details->>sourceId&job_id=in.({','.join(chunk)})"
        req = urllib.request.Request(u, headers={"apikey": key, "Authorization": f"Bearer {key}",
                                                 "User-Agent": "out-aspect-verifier/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            for row in json.loads(r.read().decode("utf-8")):
                if row.get("sourceId"):
                    m[row["job_id"]] = row["sourceId"]
    return m

def _conf_leg1(sampled, sid, canon):
    compared = mismatches = parity = unresolved = lag = drift = 0
    samples = []
    mismatch_ids = []
    for row in sampled:
        c = canon.get(sid.get(row.get("id")))
        if not c:
            unresolved += 1
            continue
        compared += 1
        expected = _CONF_TO_SJD.get(c.get("visa_signal"), c.get("visa_signal"))
        if row.get("visaSignal") != expected:
            mismatches += 1
            mismatch_ids.append(row.get("id"))
            if len(samples) < 5:
                samples.append({"uuid": row.get("id"), "sourceId": sid.get(row.get("id")),
                                "canonical": c.get("visa_signal"), "sjd": row.get("visaSignal")})
        if bool(row.get("h1bSponsor")) != (row.get("visaSignal") == "sponsor"):
            parity += 1
    # lag/drift split = DIAGNOSTIC ONLY (OUT-SEMCONF-LEG1-PROPWINDOW-2: it no longer feeds the
    # verdict; every label mismatch above is judged by row across readings). Origin, from the
    # session monitor: LAG = the artifact equals the Supabase details->enriched derivation
    # ("bridge lag", routed to INF); DRIFT = it does not. The producer has read R2 only since
    # INF-SJD-SCAN-PAUSE-1 (2026-08-31), so the split now says only whether Supabase agrees with
    # the artifact. Kept because the session twin still gates on it and both twins publish the
    # same leg-1 numbers. Known gap, unchanged: a mismatch whose lookup returns no row is in
    # neither count (seen live 11-06: 1/374, lag=0 drift=0). A lookup failure still routes to
    # the unmeasured RED (D146 Decision 3 / F9).
    if mismatch_ids:
        url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
        queries = []
        uuid_ids = [i for i in mismatch_ids if _UUID_RE.match(i)]
        direct_ids = [i for i in mismatch_ids if not _UUID_RE.match(i)]
        for j in range(0, len(uuid_ids), 50):
            chunk = uuid_ids[j:j + 50]
            queries.append(f"{url}/rest/v1/jobs?select=job_id,details->enriched&job_id=in.({','.join(chunk)})")
        for j in range(0, len(direct_ids), 50):
            chunk = [urllib.parse.quote(i, safe="") for i in direct_ids[j:j + 50]]
            queries.append(f"{url}/rest/v1/jobs?select=job_id,source_id,details->enriched&source_id=in.({','.join(chunk)})")
        sjd_by_key = {r.get("id"): r for r in sampled}
        for u in queries:
            req = urllib.request.Request(u, headers={"apikey": key, "Authorization": f"Bearer {key}",
                                                     "User-Agent": "out-aspect-verifier/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                for row in json.loads(r.read().decode("utf-8")):
                    e = row.get("enriched") or {}
                    vs = e.get("visaSignal")
                    derived = (_CONF_TO_SJD.get(vs if vs is not None else "none", "none")
                               if vs is not None else
                               ("sponsor" if e.get("sponsorsVisa") is True else
                                "possible" if e.get("possibleSponsor") is True else "none"))
                    srow = sjd_by_key.get(row.get("source_id") or row.get("sourceId") or row.get("job_id"))
                    if srow is not None and srow.get("visaSignal") == derived:
                        lag += 1
                    else:
                        drift += 1
    return {"compared": compared, "mismatches": mismatches, "drift": drift, "parity": parity,
            "lag": lag, "unresolved": unresolved, "ids": mismatch_ids, "samples": samples}

def _conf_leg1_retest(ids, by_id, sid, canon):
    """Explicit re-test of the ids that disagreed at the previous reading, against the FULL
    current artifact and the current canonical. The 400-sample is re-drawn on nearly every
    artifact build (measured 11-25: 265/400 ids kept between two builds a minute apart), so
    waiting for the sampler to pick a row again is not a test. Pure: no Supabase, no lag/drift
    classify. gone = id no longer in the artifact (nothing rendered, nothing to disagree with).
    """
    out = {"tested": 0, "still": [], "healed": 0, "gone": 0, "unresolved": 0, "parity": 0}
    for i in ids:
        row = by_id.get(i)
        if not isinstance(row, dict):
            out["gone"] += 1
            continue
        c = canon.get(sid.get(i))
        if not c:
            out["unresolved"] += 1
            continue
        out["tested"] += 1
        expected = _CONF_TO_SJD.get(c.get("visa_signal"), c.get("visa_signal"))
        if row.get("visaSignal") == expected:
            out["healed"] += 1
        else:
            out["still"].append(i)
        if bool(row.get("h1bSponsor")) != (row.get("visaSignal") == "sponsor"):
            out["parity"] += 1
    return out

def _artifact_fp(rows):
    """Content fingerprint of the artifact rows. Equal across two readings = the artifact
    content did not change between them. Diagnostic only (never gates a verdict)."""
    try:
        return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    except Exception:
        return None

def _conf_leg1_run(prev_hist, disagreeing_now):
    """Consecutive HOURLY readings, ending at this one, that carried a leg-1 label
    disagreement; 0 when this reading has none (a clean reading ends the run). Bucketed by
    hour so two runs minutes apart count once; stops at the first malformed or clean entry.
    Informational: it makes a chronic rotation of fresh transients visible (such a rotation
    never REDs - every row is seen in one reading only)."""
    if not disagreeing_now:
        return 0
    hours = {NOW.isoformat()[:13]}
    for h in reversed(prev_hist[-_CONF_LEG1["history_depth"]:]):
        if not isinstance(h, dict) or not isinstance(h.get("leg1_mismatches"), int):
            break
        if h["leg1_mismatches"] <= 0 or not isinstance(h.get("ts"), str):
            break
        hours.add(h["ts"][:13])
    return len(hours)

def _conf_leg1_evidence(carried, new_ids, trigger):
    """Trailing leg-1 clause for the evidence line: the explicit re-test outcome (so a healed
    prior sighting is closed visibly, even on a GREEN reading) and, when the trigger label is
    not already A1, a first sighting."""
    parts = []
    if carried:
        parts.append(f"leg-1 prior ids re-tested: {carried['tested']} tested, {carried['healed']} healed, "
                     f"{len(carried['still'])} still wrong, {carried['gone']} gone, "
                     f"{carried['unresolved']} not comparable")
    if new_ids and trigger not in ("A", "A1"):
        parts.append(f"leg-1 first sighting (propagating): {len(new_ids)} row(s) "
                     f"[{', '.join(new_ids[:5])}]")
    return (" | " + "; ".join(parts)) if parts else ""

def _conf_leg2(sampled, sid, canon, rng):
    companies = []
    seen_co = set()
    for r in sampled:
        co = (r.get("company") or "").strip()
        if co and co not in seen_co:
            seen_co.add(co)
            companies.append(co)
    chosen = _conf_pick(rng, companies, min(_CONF["companies"], len(companies)))
    def key(co, ro):
        return f"{(co or '').lower().strip()}::{(ro or '').lower().strip()}"
    sjd_by_key = {key(r.get("company"), r.get("role")): r for r in sampled}
    landing_rows = []
    name_misses = 0
    fetch_failures = 0

    def fetch_one(co):
        # _fetch returns raw text (README/regex helper); the landing API speaks JSON.
        return co, json.loads(_fetch(f"{_CONF['landing']}/?company={urllib.parse.quote(co)}&per_page=50", timeout=20))

    deadline = time.monotonic() + _CONF["budget_s"]
    budget_blown = False
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(fetch_one, co) for co in chosen]
        for fut in futs:
            left = deadline - time.monotonic()
            if left <= 0:
                budget_blown = True
                fetch_failures += 1
                fut.cancel()
                continue
            try:
                co, page = fut.result(timeout=max(1, left))
                rows = page.get("jobs") or []
                if rows:
                    landing_rows.extend(rows)
                else:
                    name_misses += 1
            except Exception:
                fetch_failures += 1
    compared = mismatches = 0
    seen_keys = set()
    samples = []
    for lr in landing_rows:
        k = key(lr.get("company"), lr.get("role"))
        if k in seen_keys:
            continue  # dedupe: distinct (company,role) pairs only (design Decision 2)
        s = sjd_by_key.get(k)
        if s is None:
            continue
        c = canon.get(sid.get(s.get("id")))
        if not c:
            continue
        seen_keys.add(k)
        compared += 1
        expected = _CONF_TO_SJD.get(c.get("visa_signal"), c.get("visa_signal"))
        if lr.get("visaSignal") != expected:
            mismatches += 1
            if len(samples) < 5:
                samples.append({"company": lr.get("company"), "role": lr.get("role"),
                                "canonical": c.get("visa_signal"), "landing": lr.get("visaSignal")})
    return {"compared": compared, "mismatches": mismatches, "companies_attempted": len(chosen),
            "company_fetch_failures": fetch_failures, "company_name_misses": name_misses,
            "distinct": True, "samples": samples}

def _conformance_verdict(prev, cur):
    """Pure trigger (design Decision 2). Returns (status, trigger, like_for_like,
    era, zero_streak, reason). Era semantics: the Z clause is armed by the PREVIOUS
    state (>=2 consecutive zero runs); a run with mismatches then fires Z and
    publishes the reset (DIRTY, streak 0) for the next run."""
    leg1, leg2 = cur["leg1"], cur["leg2"]
    prev_streak = (prev or {}).get("zero_streak", 0)
    armed = prev_streak >= 2
    zero_streak = (prev_streak + 1) if (prev and leg2["mismatches"] == 0 and leg2["compared"] >= _CONF["min_matched"]) else 0
    era = "CLEAN" if zero_streak >= 2 else "DIRTY"
    prev_established = bool(prev and prev.get("baseline_established"))
    if prev is None or not prev_established:
        if prev is None:
            cur["baseline_established"] = False
            return "YELLOW", "baseline", False, era, zero_streak, "baseline establishing (first run)"
    else:
        cur["baseline_established"] = True
    if leg2["compared"] == 0 and leg1["compared"] == 0:
        return "RED", "U", False, era, zero_streak, "unmeasured: no comparisons resolved (sources/join dead)"
    if cur.get("unmeasured"):
        return "RED", "U", False, era, zero_streak, f"unmeasured: {cur['unmeasured']}"
    # OUT-SEMCONF-LEG1-PROPWINDOW-2 (supersedes the PROPWINDOW-1 count guard). Leg-1 label
    # disagreements are judged by ROW, across readings - never by count in one reading:
    #   parity > 0 on any tested row -> RED A now (artifact-internal; timing cannot cause it)
    #   a prior id still wrong        -> RED A "persisted" (a frozen artifact included)
    #   otherwise, any disagreement   -> first sighting: non-RED, published as "propagating"
    #       with count + ids (the A1 branch below); RED only if the same row is still wrong at
    #       the next reading.
    # So a one-reading transient cannot RED. Every RED trigger sits ABOVE the non-RED leg-1
    # state (the PROPWINDOW-1 A1 branch sat above T1 and masked a leg-2 ceiling RED).
    # Caller writes cur["leg1_carried"] = explicit re-test of the previous reading's ids (or
    # None) and cur["leg1_persisted"] = its still-wrong ids ([] when the previous reading is too
    # recent to be "the next reading", or when nothing was carried).
    carried = cur.get("leg1_carried") or {}
    if leg1["parity"] > 0 or carried.get("parity"):
        return "RED", "A", False, era, zero_streak, "leg1 parity > 0 (artifact-internal, instant RED)"
    persisted = cur.get("leg1_persisted") or []
    if persisted:
        same = cur.get("artifact_same")
        note = ("artifact content unchanged since the prior reading" if same
                else "artifact rebuilt since the prior reading" if same is False
                else "artifact change since the prior reading unknown")
        return "RED", "A", False, era, zero_streak, (
            f"leg1 {len(persisted)} row(s) still wrong at a 2nd reading [{', '.join(persisted[:5])}] ({note})")
    if armed and leg2["mismatches"] > 0:
        return "RED", "Z", False, era, zero_streak, "post-fix zero-tolerance: mismatch in CLEAN era"
    l4l = bool(prev and prev_established and prev.get("leg2") and
               abs(leg2["compared"] - prev["leg2"]["compared"]) <= _CONF["l4l"] * max(1, prev["leg2"]["compared"]))
    prev_rate_ge = bool(l4l and prev["leg2"]["compared"] and
                        prev["leg2"]["mismatches"] / prev["leg2"]["compared"] >= _CONF["ceiling"])
    cur_rate = leg2["mismatches"] / leg2["compared"] if leg2["compared"] else 0.0
    if l4l and prev_rate_ge and cur_rate >= _CONF["ceiling"]:
        return "RED", "T1", True, era, zero_streak, f"2-strike ceiling: rate {cur_rate:.1%} >= 25% twice"
    deg = (leg2["companies_attempted"] and
           leg2["company_fetch_failures"] / leg2["companies_attempted"] > _CONF["degrade_share"]) or cur.get("budget_blown")
    if 0 < leg2["compared"] < _CONF["min_matched"]:
        return "YELLOW", "thin", l4l, era, zero_streak, f"thin leg-2 ({leg2['compared']} < {_CONF['min_matched']})"
    if deg:
        return "YELLOW", "degraded", l4l, era, zero_streak, "degraded (fetch failures / budget)"
    # First sighting (non-RED). Sits below thin/degraded on purpose: those labels are unchanged,
    # and the evidence line still carries the sighting (_conf_leg1_evidence).
    new_ids = cur.get("leg1_new_ids") or []
    if new_ids:
        run_n = int(cur.get("leg1_run") or 1)
        age = cur.get("prev_age_min")
        recent = age is not None and age < _CONF_LEG1["persist_min"]
        recent_still = recent and bool((cur.get("leg1_carried") or {}).get("still"))
        head = (f"leg1 {len(new_ids)} row(s) still wrong ({age:.0f} min since the prior reading; "
                f"persistence not judged yet)" if recent_still else
                f"leg1 {len(new_ids)} row(s) disagree, first sighting (propagating)")
        return "YELLOW", "A1", l4l, era, zero_streak, (
            f"{head} [{', '.join(new_ids[:5])}]; "
            f"RED only if still wrong at the next hourly reading"
            + (f"; {run_n} consecutive hourly reading(s) with a leg-1 disagreement" if run_n > 1 else "")
            + ("" if recent_still else
               (f"; previous reading only {age:.0f} min old, persistence not judged yet"
                if recent else "")))
    if cur_rate >= _CONF["ceiling"]:
        return "GREEN", "none", l4l, era, zero_streak, (f"leg2 rate {cur_rate:.1%} at or above the 25% ceiling on {leg2['compared']} compared rows; "
                                                       "no second strike: the previous reading is not like-for-like or sits under the ceiling")
    return "GREEN", "none", l4l, era, zero_streak, f"leg2 rate {cur_rate:.1%} < 25% 2-strike ceiling"

def c_semantic_conformance():
    rng = _conf_lcg()
    # The previous reading is read first: its leg-1 ids are resolved together with the sample's
    # (inside the unmeasured machinery, so a resolve failure stays a fail-closed RED).
    prev_payload = proxy_json("out-aspect-status.json") or _r2_json("data/out-aspect-status.json")
    prev_rider = prev_payload.get("rider_state") if isinstance(prev_payload, dict) else None
    prev = prev_rider.get("semantic_conformance") if isinstance(prev_rider, dict) else None
    prev = prev if isinstance(prev, dict) else None  # malformed prev = baseline restart (Decision 3)
    if prev is not None and prev.get("baseline_established") is None:
        prev = None
    prev_ids_raw = prev.get("leg1_retest_ids") if prev else None
    prev_ids = sorted({i for i in prev_ids_raw if isinstance(i, str)}) if isinstance(prev_ids_raw, list) else []
    try:
        enriched = _r2_json_or_jsonl("data/enriched_jobs.json")
        if enriched is None:
            raise RuntimeError("enriched R2 read failed")
        rows = enriched if isinstance(enriched, list) else enriched.get("jobs") or []
        canon = {r.get("id"): r for r in rows if isinstance(r, dict) and r.get("visa_signal")}
        art = _sjd_artifact()
        if art is None:
            raise RuntimeError("sjd artifact R2 read failed")
        sjd_rows = art if isinstance(art, list) else art.get("jobs") or art.get("data") or []
        sampled = _conf_pick(rng, sjd_rows, _CONF["sample"])
        sid = _conf_resolve_ids([r.get("id") for r in sampled if isinstance(r, dict) and r.get("id")] + prev_ids)
        leg1 = _conf_leg1(sampled, sid, canon)
        leg2 = _conf_leg2(sampled, sid, canon, rng)
    except Exception as e:
        # F9 (adversary): source failures route through the unmeasured machinery (RED 1-strike
        # with reason + populated rider_state), never verify()'s crash-RED — the evidence line
        # and state must stay debuggable at the matrix.
        _RIDER_STATE["semantic_conformance"] = {
            "generated_at": NOW.isoformat(), "baseline_established": None,
            "era": "DIRTY", "unmeasured": str(e)[:160], "verdict": "RED", "trigger": "U",
        }
        return "RED", f"unmeasured: {str(e)[:160]} | " \
                      f"owner: {'; '.join(f'{k}={v}' for k, v in _CONF['owner'].items())}", \
            "ci:verify-out-aspect-status.py legs 1+2 (visa label conformance)"
    # OUT-SEMCONF-LEG1-PROPWINDOW-2: persistence by ROW. The previous reading's disagreeing ids
    # are re-tested explicitly against the full artifact (the 400-sample is re-drawn on nearly
    # every build, so a sampler hit is luck, not a test). Still wrong -> this reading REDs as
    # "persisted" (a frozen artifact included: nothing else watches whether sjd-jobs.json is
    # rebuilt). Healed or gone -> closed. Any disagreement in this reading is a first sighting
    # ("propagating") and never RED by itself. Cause-agnostic on purpose: the 11-20 and 11-24
    # incidents are "timing" only by hypothesis.
    by_id = {r.get("id"): r for r in sjd_rows if isinstance(r, dict)}
    carried = _conf_leg1_retest(prev_ids, by_id, sid, canon) if prev_ids else None
    still = carried["still"] if carried else []
    prev_age = None
    if prev and isinstance(prev.get("generated_at"), str):
        try:
            prev_age = _iso_min(prev["generated_at"], NOW.isoformat())
        except Exception:
            prev_age = None  # unparseable stamp: judge persistence (fail-closed)
    judged = bool(still) and not (prev_age is not None and prev_age < _CONF_LEG1["persist_min"])
    persisted = still if judged else []
    new_ids = sorted((set(leg1["ids"]) | set(still)) - set(persisted))
    artifact_fp = _artifact_fp(sjd_rows)
    hist_raw = prev.get("history") if prev else None
    prev_hist = [h for h in hist_raw if isinstance(h, dict)] if isinstance(hist_raw, list) else []
    cur = {"leg1": leg1, "leg2": leg2, "leg1_carried": carried, "leg1_persisted": persisted,
           "leg1_new_ids": new_ids,
           "leg1_run": _conf_leg1_run(prev_hist, bool(new_ids or persisted)),
           "artifact_same": ((prev["artifact_fp"] == artifact_fp)
                             if prev and artifact_fp and prev.get("artifact_fp") else None),
           "prev_age_min": prev_age}
    status, trigger, l4l, era, zero_streak, reason = _conformance_verdict(prev, cur)
    prev_l2 = (prev or {}).get("leg2") or {}
    prev_txt = (f"{prev_l2.get('mismatches')}/{prev_l2.get('compared')}"
                if prev_l2.get("compared") is not None else "n/a")
    rate = leg2["mismatches"] / leg2["compared"] if leg2["compared"] else 0.0
    reason += _conf_leg1_evidence(carried, new_ids, trigger)
    _RIDER_STATE["semantic_conformance"] = {
        "generated_at": NOW.isoformat(),
        "baseline_established": cur.get("baseline_established", bool(prev)),
        "era": era, "zero_streak": zero_streak,
        "prev_run_rate_ge_ceiling": bool(l4l and prev_l2 and prev_l2.get("compared") and
                                         prev_l2["mismatches"] / prev_l2["compared"] >= _CONF["ceiling"]),
        "leg1": {k: leg1[k] for k in ("compared", "mismatches", "drift", "parity", "lag", "unresolved")},
        "leg1_state": "persisted" if persisted else ("propagating" if new_ids else "clean"),
        "leg1_ids": sorted(set(leg1["ids"]) | set(still))[:_CONF_LEG1["ids_cap"]],
        "leg1_retest_ids": sorted(set(leg1["ids"]) | set(still)),
        "leg1_run": cur["leg1_run"],
        "leg1_carried": ({k: (len(v) if k == "still" else v) for k, v in carried.items()}
                         if carried else None),
        "artifact_fp": artifact_fp,
        "artifact_same": cur["artifact_same"],
        "leg2": {k: leg2[k] for k in ("compared", "mismatches", "companies_attempted",
                                      "company_fetch_failures", "company_name_misses", "distinct")},
        "verdict": status, "trigger": trigger, "like_for_like": l4l,
        "history": (prev_hist + [{"ts": NOW.isoformat(),
                                  "leg1_compared": leg1["compared"],
                                  "leg1_mismatches": len(set(leg1["ids"]) | set(still)),
                                  "leg1_parity": leg1["parity"] + (carried["parity"] if carried else 0),
                                  "leg1_persisted": len(persisted),
                                  "leg2_compared": leg2["compared"], "leg2_mismatches": leg2["mismatches"],
                                  "leg2_fetch_failures": leg2["company_fetch_failures"],
                                  "verdict": status, "trigger": trigger}])[-_CONF_LEG1["history_depth"]:],
        "history_baseline_reset": prev_hist == [],
        "samples": (leg1["samples"] + leg2["samples"])[:5],
    }
    ev = (f"leg1 {leg1['drift']}/{leg1['compared']} drift, {leg1['parity']} parity ({leg1['lag']} lag) | "
          f"leg2 {leg2['mismatches']}/{leg2['compared']} distinct ({rate:.1%}) "
          f"prev {prev_txt} | trigger {trigger} | "
          f"owner: {'; '.join(f'{k}={v}' for k, v in _CONF['owner'].items())} | {reason}")
    return status, ev, "ci:verify-out-aspect-status.py legs 1+2 (visa label conformance)"

def _runs_full(repo, workflow, limit, fields="status,conclusion,createdAt,startedAt,updatedAt,event"):
    out = gh_json(["run", "list", "-R", repo, "-w", workflow, "-L", str(limit),
                   "--json", fields])
    return [r for r in (out or []) if r.get("status") == "completed"]

def _supabase_metric(key):
    # pipeline_metrics single row (key, data) - the DASH /api/data reader's exact shape.
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key_env = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key_env:
        return None
    try:
        q = urllib.parse.quote(f"key=eq.{key}&select=key,data", safe="=&")
        req = urllib.request.Request(
            f"{url}/rest/v1/pipeline_metrics?{q}",
            headers={"apikey": key_env, "Authorization": f"Bearer {key_env}",
                     "User-Agent": "out-aspect-verifier/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.loads(r.read().decode("utf-8"))
        return (rows[0] or {}).get("data") if rows else None
    except Exception:
        return None

def _iso_min(a, b):
    """Minutes from ISO datetime a to b (b - a, negative if a later)."""
    return (datetime.datetime.fromisoformat(b.replace("Z", "+00:00"))
            - datetime.datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds() / 60.0

def c_discord_conformance():
    # PHASE2 / hole#2 closer (D148; design DiscordDesigner): Discord posting conformance as a
    # measured aspect. MONITORING ONLY - it must never mutate posting cadence/copy/routing
    # (user-visible, operator-gated). Classes: LATE/VERY-LATE (pool->post latency, gh run
    # pairing), MISS (fetch moving, Discord silent >=90m), REPOST + CONTENT-CRITICAL (R2
    # discord-verification.json critical counts - the consumer that never existed), VERIFIER-
    # DEAD (post-linked verification artifact staleness; the DAILY cron artifact is IGNORED by
    # design - it is almost always >60m old and must not false-RED), ROUTE-ERR (receipt
    # channelId vs expected-channels, 6h stride; residual: pre-deletion wrong-channel moves are
    # invisible at receipt level. verify-discord's verifyRouting stub is filled since
    # OUT-DISCORD-VERIFIER-BLINDSPOT-1 leg b: its routingErrors count is Location state vs
    # channel coverage, its degreeInvariant count is the degree line vs the poster sidecar).
    # Transient late events are budget noise (GH runner jitter);
    # sustained silence pages. Self-heal: a late post downgrades MISS to late evidence.
    posts = _runs_full(f"{ORG}/jobs-data-2026", "post-to-discord.yml", _DISCORD["runs_post"])
    if not posts:
        return "RED", "unmeasured: no completed post-to-discord runs visible (gh api)", "gh-api:runs"
    now_iso = NOW.isoformat()
    window_start = (NOW - datetime.timedelta(hours=24)).isoformat()
    all_posts = sorted(posts, key=lambda r: r["createdAt"])
    win_posts = [r for r in all_posts if r["createdAt"] >= window_start]
    fetches = _runs_full(f"{ORG}/jobs-aggregator-private", "fetch-jobs.yml",
                         _DISCORD["runs_fetch"], fields="status,conclusion,createdAt,updatedAt")
    fetch_read_ok = bool(fetches)
    # The honest measured window is the INTERSECTION of what both run lists actually cover
    # (at a ~15-min post cadence a fixed -L tail may not reach a full 24h; claiming 24h on a
    # 6h sample manufactured false MISS windows on the first local run - D148 correction).
    span_start = max(window_start,
                     all_posts[0]["createdAt"] if all_posts else window_start,
                     min((f.get("createdAt", window_start) for f in fetches), default=window_start))
    win_posts = [r for r in all_posts if r["createdAt"] >= span_start]
    win_fetch = [f for f in fetches if f.get("updatedAt") and f["updatedAt"] >= span_start]
    span_h = round(_iso_min(span_start, now_iso) / 60, 1)
    # LATE / VERY-LATE + pairing gaps: for each window post run, latency = post start minus
    # the latest fetch COMPLETION at-or-before it (fetch wave-links enrich + discord).
    lates, very_lates, latencies = 0, 0, []
    f_done = sorted((f["updatedAt"] for f in win_fetch if f.get("conclusion") == "success"))
    for p in sorted(win_posts, key=lambda r: r["createdAt"]):
        prior = [t for t in f_done if t <= p["createdAt"]]
        if not prior:
            continue
        gap = _iso_min(prior[-1], p["createdAt"])
        latencies.append(gap)
        if gap > _DISCORD["late_min"]:
            lates += 1
        if gap > _DISCORD["very_late_min"]:
            very_lates += 1
    # MISS: longest fetch-completion -> next-post-start gap in window (unrecovered silence).
    miss_windows, max_gap = 0, 0.0
    if f_done:
        p_starts = sorted(p["createdAt"] for p in win_posts)
        for t in f_done:
            nxt = next((s for s in p_starts if s >= t), None)
            g = _iso_min(t, nxt) if nxt else _iso_min(t, now_iso)
            max_gap = max(max_gap, g)
            if g > _DISCORD["miss_min"]:
                miss_windows += 1
    # REPOST + CONTENT-CRITICAL + artifact freshness (post-linked only).
    art = _r2_json("data/discord-verification.json")
    reposts = content_crit = hist_loc = 0
    art_note = "artifact unreadable"
    if isinstance(art, dict):
        cc = art.get("criticalIssuesCount") or {}
        reposts = cc.get("recentSameIdReposts") or 0
        # OUT D3 (2026-12-12): dual-severity location alerting.
        # Recent (<24h) and structural (missing-field on job embed) location errors stay RED;
        # historical unspecified-location errors route to the low-traffic YELLOW recurrence guard below.
        if "recentLocationErrors" in cc or "structuralLocationErrors" in cc:
            loc_crit = (cc.get("recentLocationErrors") or 0) + (cc.get("structuralLocationErrors") or 0)
            hist_loc = cc.get("historicalLocationErrors") or 0
        else:
            loc_crit = cc.get("locationErrors") or 0
            hist_loc = 0
        # routingErrors = routing_state_mismatch, degreeInvariant = degree_invariant
        # (OUT-DISCORD-VERIFIER-BLINDSPOT-1 leg b): counted by name, never via the fallback.
        other_keys = ("injectionErrors", "routingErrors", "degreeInvariant")
        other_crit = sum(cc.get(k) or 0 for k in other_keys)
        content_crit = loc_crit + other_crit \
                      + (1 if art.get("hasCriticalIssues") and not (reposts or loc_crit or other_crit) else 0)
        art_note = f"artifact {art.get('timestamp', '?')}"
    # on an unreadable or partly unreadable sidecar is not a measurement: unmeasured is never green.
    deg_side = None
    if isinstance(art, dict):
        deg_side = (((art.get("alarmClasses") or {}).get("degree_invariant") or {}).get("sidecar"))
        if not isinstance(deg_side, dict):
            deg_side = None
    verify_runs = _runs_full(f"{ORG}/jobs-data-2026", "verify-discord.yml", 10)
    linked = [r for r in verify_runs if r.get("event") == "workflow_run"]
    vdead = ""
    if linked and linked[0].get("conclusion") != "success":
        vdead = "post-linked verify run FAILED"
    latest_post_done = max((p["updatedAt"] for p in win_posts), default=None)
    if latest_post_done and isinstance(art, dict):
        age = _iso_min(latest_post_done, art.get("timestamp", now_iso))
        if age > 0:  # artifact predates the newest post run = its verification never landed
            if age > _DISCORD["artifact_stale_red_min"]:
                vdead = vdead or f"verification artifact stale {age:.0f}m past newest post run"
            elif age > _DISCORD["artifact_stale_warn_min"]:
                vdead = vdead or f"verification artifact pending {age:.0f}m past newest post run"
    # ROUTE-ERR receipt audit at stride (posted_jobs.json is MB-scale; 6h keeps egress small).
    route_err, audited = 0, 0
    prev_rider = (proxy_json("out-aspect-status.json") or _r2_json("data/out-aspect-status.json")
                  or {}).get("rider_state", {}).get("discord_conformance", {})
    last_audit = prev_rider.get("last_receipt_audit_at")
    due = (not last_audit) or _iso_min(last_audit, now_iso) >= _DISCORD["receipt_stride_h"] * 60
    if due:
        exp = _supabase_metric("expected-channels")
        if isinstance(exp, dict):
            known_ids = {c.get("id") for c in exp.get("channels", []) if isinstance(c, dict)}
            pj = _r2_json("data/posted_jobs.json")
            for job in ((pj or {}).get("jobs") or [])[:500]:
                for cid, meta in ((job.get("discordPosts") or {}).items()):
                    audited += 1
                    if cid not in known_ids:
                        route_err += 1
        last_audit = now_iso
    reds, ylows = [], []
    if miss_windows:
        reds.append(f"MISS: {miss_windows} fetch->post gap(s) > {_DISCORD['miss_min']}m (max {max_gap:.0f}m)")
    if reposts:
        reds.append(f"REPOST: {reposts} sameIdReposts")
    if content_crit:
        reds.append(f"CONTENT-CRITICAL: {content_crit}")
    prev_hist_loc = prev_rider.get("historical_location_errors")
    if hist_loc >= 3:
        ylows.append(f"historical location errors recurring ({hist_loc} in audit window >= 3)")
    elif isinstance(prev_hist_loc, int) and hist_loc > prev_hist_loc:
        ylows.append(f"historical location errors grew ({prev_hist_loc} -> {hist_loc})")
    if isinstance(deg_side, dict):
        if deg_side.get("source") == "unreachable":
            ylows.append(f"degree invariant unmeasured: sidecar unreachable ({deg_side.get('reason', 'no reason')})")
        elif (deg_side.get("failedFiles") or 0) > 0 or deg_side.get("measured") == "partial":
            ylows.append(f"degree invariant partly measured: {deg_side.get('failedFiles')} of "
                         f"{deg_side.get('files')} sidecar files unreadable")
    if "FAILED" in vdead or "stale" in vdead:
        reds.append(vdead)
    elif vdead:
        ylows.append(vdead)
    if very_lates:
        ylows.append(f"{very_lates} very-late post start(s) > {_DISCORD['very_late_min']}m after pool")
    elif lates > 5:
        ylows.append(f"{lates} late post starts > {_DISCORD['late_min']}m (budget 5/24h)")
    if route_err:
        reds.append(f"ROUTE-ERR: {route_err} receipt(s) to non-expected channel ids")
    if not fetch_read_ok:
        ylows.append("fetch runs unreadable (private repo scope) - latency/miss classes unmeasured this run")
    p50 = sorted(latencies)[len(latencies) // 2] if latencies else None
    status = "RED" if reds else ("YELLOW" if ylows else "GREEN")
    ev = (f"{span_h}h window: {len(win_posts)} posts, {miss_windows} miss") \
        + (f", p50 lat {p50:.0f}m" if p50 is not None else "") \
        + f", {lates} late/{very_lates} very-late, {reposts} repost, {route_err} route-err" \
        + f"; {art_note}" \
        + (f"; receipts audited {audited} (stride {last_audit[:16] if last_audit else 'n/a'})") \
        + f"; thresholds {_DISCORD['late_min']}/{_DISCORD['very_late_min']}/{_DISCORD['miss_min']}m" \
        + (" | " + "; ".join((reds + ylows)[:3]) if (reds or ylows) else "")
    if miss_windows or very_lates or lates > 5:
        # Owner label for the timing classes, same "| owner:" pattern as semantic_conformance:
        # check-40 passes the evidence to Discord verbatim, and without it every fetch-wave
        # stall was attributed to OUT. AGG owns the fetch wave wall; cancelled fetch runs are
        # the cancel-cascade class INF's check-28 watches; with the wave healthy the residual
        # owner is this module's poster.
        ev += f" | owner: {_DISCORD_OWNER_TIMING}"
    _RIDER_STATE["discord_conformance"] = {
        "generated_at": now_iso,
        "window_hours": span_h,
        "events": len(win_posts), "late": lates, "very_late": very_lates,
        "miss_windows": miss_windows, "max_gap_min": round(max_gap, 1),
        "repost": reposts, "route_err": route_err, "content_critical": content_crit,
        "historical_location_errors": hist_loc,
        "p50_latency_min": round(p50, 1) if p50 is not None else None,
        "artifact": art_note, "fetch_runs_read": fetch_read_ok,
        "last_receipt_audit_at": last_audit,
        "thresholds": dict(_DISCORD),
    }
    return status, ev, "gh-api:runs+R2:discord-verification+supabase:expected-channels"

_APPLY_REACH_SURFACES = ("discord", "boards")


def _unread_text(s):
    """`unread 49 of 179: class 32, class 10, …`: every class in the sampler's order (largest
    first), the boards whose README could not be read named beside their class. The line kept
    the two largest only until 2026-12-29 and so dropped the worst class on the boards surface
    (OUT-AUDIT-SCOPE-1, F-20)."""
    names = ", ".join(str(b) for b in (s.get("boards_unreadable") or []) if b)
    classes = s.get("unread_classes") or {}
    text = ", ".join(f"{k} {v}" + (f" (README unreadable: {names})" if k == "unreadable surface" and names else "")
                     for k, v in classes.items())
    if names and "unreadable surface" not in classes:
        text = f"{text} (README unreadable: {names})" if text else f"README unreadable: {names}"
    return f"unread {s.get('uncertain', 0)} of {s.get('sampled', 0)}" + (f": {text}" if text else "")


def apply_reach_verdict(art, now=None, th=None):
    """Pure. One line per surface over the sampler's day of readings (operator word 2026-12-25,
    RULINGS.md): RED only on a surface whose measured pool is at or above its minimum and
    reaches the employer on fewer than the floor. Under the minimum, a missing surface, the
    hourly shape, an unreadable or a stale artifact is YELLOW and says so: never a green zero.
    Every line carries the unread share by every class, the unreadable boards named, so blindness
    is published, never hidden."""
    now = now or NOW
    ar = _apply_reach_th(th)
    floor, window_h, max_age = ar["floor"], ar["window_h"], ar["max_age_min"]
    if not isinstance(art, dict):
        return "YELLOW", "out-apply-reach.json unreachable (reach unmeasured)"
    try:
        age = (now - datetime.datetime.fromisoformat(str(art.get("generated_at", "")).replace("Z", "+00:00"))).total_seconds() / 60
    except Exception:
        age = None
    if age is None or age < -5 or age > max_age:
        return "YELLOW", f"out-apply-reach.json {'undated' if age is None else f'{age:.0f} min old'} (reach unmeasured)"
    if art.get("version") != 2 or not isinstance(art.get("surfaces"), dict):
        return "YELLOW", ("out-apply-reach.json is not the day's pool (an hourly sample, or a shape this verifier "
                          "does not know): reach unmeasured")
    lines, red, unknown = [], [], 0
    for name in _APPLY_REACH_SURFACES:
        s = art["surfaces"].get(name) or {}
        measured, live = s.get("measured"), s.get("live")
        readable = all(isinstance(x, int) and not isinstance(x, bool) for x in (measured, live))
        note = f"; {s['note']}" if s.get("note") else ""
        unread = _unread_text(s)
        minimum = ar["min_pool"].get(name, 0)
        if not readable or measured <= 0:
            unknown += 1
            lines.append(f"{name}: cannot know ({s.get('reason') or s.get('note') or 'nothing measured'}); {unread}")
            continue
        if measured < minimum:
            unknown += 1
            lines.append(f"{name}: cannot know ({measured} readable of {s.get('sampled', measured)} sampled in "
                         f"{window_h}h, minimum {minimum}); {unread}")
            continue
        share = live / measured
        dead_by = ", ".join(f"{k} {v}" for k, v in (s.get("dead_by_family") or {}).items())
        dead = f"; dead {measured - live}" + (f" ({dead_by})" if dead_by else "") if measured > live else ""
        line = f"{name} {live}/{measured} = {share:.0%} in {window_h}h" + dead + "; " + unread + note
        (red if share < floor else lines).append(line)
    if red:
        return "RED", f"under the {floor:.0%} floor: " + "; ".join(red + lines)
    if unknown:
        return "YELLOW", "; ".join(lines)
    return "GREEN", "; ".join(lines)

def c_apply_reach():
    art, source = proxy_json("out-apply-reach.json"), "proxy:out-apply-reach"
    if not art:
        art, source = _r2_json("data/out-apply-reach.json"), "r2:data/out-apply-reach.json"
    status, evidence = apply_reach_verdict(art)
    return status, evidence, source

CHECKS = {
    "data_quality": c_data_quality,
    "readme_truth": c_readme_truth, "liveness_canary": c_liveness_canary,
    "semantic_conformance": c_semantic_conformance,
    "asset_drift": c_asset_drift, "discord_conformance": c_discord_conformance,
    "apply_reach": c_apply_reach,
}

def verify():
    aspects = {}
    for name, fn in CHECKS.items():
        try:
            status, evidence, source = fn()
        except Exception as e:
            status, evidence, source = "RED", f"check error: {e}", "verifier-error"
        aspects[name] = {"status": status, "evidence": evidence, "source": source}
    result = {"module": "OUT", "generated_at": NOW.isoformat(), "aspects": aspects}
    if _RIDER_STATE:
        result["rider_state"] = _RIDER_STATE
    return result

if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        run_self_test()
        sys.exit(0)
    result = verify()
    print(json.dumps(result, indent=2))
    counts = {}
    for a in result["aspects"].values():
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    print(f"\nSummary: {counts}", file=sys.stderr)
