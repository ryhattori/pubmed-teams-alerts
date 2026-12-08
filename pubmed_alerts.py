"""Post new PubMed papers matching saved searches to Microsoft Teams channels.

Each search in searches.json is checked with NCBI E-utilities. Papers added to
PubMed in the last LOOKBACK_DAYS that have not been posted before are sent, one
Adaptive Card per paper, to that search's Teams webhook (a Power Automate
"When a Teams webhook request is received" flow).

Webhook URLs come from environment variables (GitHub Actions secrets), never
from files in the repo.

Usage:
  python pubmed_alerts.py --dry-run          # print what would be posted
  python pubmed_alerts.py --seed             # mark current papers as seen, post nothing
  python pubmed_alerts.py                    # post new papers and update state
  python pubmed_alerts.py --test SEARCH_KEY  # post one labeled test card
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SEARCHES_FILE = ROOT / "searches.json"
STATE_FILE = ROOT / "state" / "posted.json"

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
TOOL = "hattori-lab-pubmed-alerts"
LOOKBACK_DAYS = 7          # window re-checked every run; dedupe handles overlap
STATE_KEEP_DAYS = 120      # forget posted PMIDs after this long
MAX_POSTS_PER_RUN = 40     # safety cap per search so a bad query can't flood a channel
POST_DELAY_S = 4.0         # pause between Teams posts
BACKFILL_DELAY_S = 30.0    # Teams throttles Flow-bot bursts (HTTP 429, Retry-After 25 s)

JOURNAL_NAMES: dict = {}
PRIVATE_FILE = ROOT / "private.local.json"   # local-only (gitignored) queries + journal names


def _private() -> dict:
    if PRIVATE_FILE.exists():
        return json.loads(PRIVATE_FILE.read_text(encoding="utf-8"))
    return {}


def journal_names() -> dict:
    """Display names keyed by PubMed's journal abbreviation (MedlineTA), from the
    JOURNAL_NAMES_JSON secret or the local private file. Kept out of the repo."""
    raw = os.environ.get("JOURNAL_NAMES_JSON")
    if raw:
        return json.loads(raw)
    return _private().get("journal_names", {})


def search_query(s: dict) -> str:
    q = os.environ.get(s["query_env"]) or _private().get("queries", {}).get(s["key"])
    if not q:
        raise SystemExit(f"No query for '{s['key']}': set {s['query_env']} or {PRIVATE_FILE.name}")
    return q


def _tidy_journal(title: str) -> str:
    """Fallback display name from PubMed's catalog title: drops parenthetical and
    ' : ABBR' suffixes and capitalizes words."""
    t = re.sub(r"\s*\(.*?\)\s*", " ", title)
    t = re.sub(r"\s*:\s*[A-Z]{1,5}$", "", t).strip(" .")
    small = {"of", "the", "and", "in", "for", "on", "a", "an", "to"}
    words = t.split()
    return " ".join(w if (i and w.lower() in small) else w[:1].upper() + w[1:]
                    for i, w in enumerate(words))

MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


# ---------------------------------------------------------------- E-utilities

def _get(endpoint: str, params: dict, retries: int = 4) -> bytes:
    params = {**params, "tool": TOOL}
    api_key = os.environ.get("NCBI_API_KEY")
    if api_key:
        params["api_key"] = api_key
    url = EUTILS + endpoint
    data = urllib.parse.urlencode(params).encode()
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": TOOL})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as exc:  # network hiccup or 429
            if attempt == retries - 1:
                raise
            wait = 2 ** attempt * 3
            print(f"  {endpoint} failed ({exc}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def search_pmids(term: str, days: int) -> list[str]:
    raw = _get("esearch.fcgi", {
        "db": "pubmed", "term": term, "retmode": "json", "retmax": 500,
        "datetype": "edat", "reldate": days, "sort": "pub_date",
    })
    return json.loads(raw)["esearchresult"]["idlist"]


def fetch_articles(pmids: list[str]) -> list[dict]:
    out = []
    for i in range(0, len(pmids), 100):
        raw = _get("efetch.fcgi", {"db": "pubmed", "id": ",".join(pmids[i:i + 100]),
                                   "retmode": "xml"})
        root = ET.fromstring(raw)
        out.extend(parse_article(a) for a in root.iter("PubmedArticle"))
        time.sleep(0.4)
    return out


# ------------------------------------------------- abstracts PubMed lacks

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
MIN_SUMMARY_CHARS = 150    # shorter page descriptions are usually generic blurbs


def _fetch(url: str, browser: bool = False) -> str:
    ua = BROWSER_UA if browser else f"{TOOL} (+https://github.com/ryhattori/pubmed-teams-alerts)"
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "text/html,application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def _clean(markup: str) -> str:
    txt = html.unescape(re.sub(r"<[^>]+>", " ", markup))
    txt = re.sub(r"\s+", " ", txt).strip()
    return re.sub(r"^(Abstract|Summary)[:.]?\s+", "", txt, flags=re.I)


def _from_europepmc(doi: str) -> str:
    q = urllib.parse.quote(f'DOI:"{doi}"')
    res = json.loads(_fetch("https://www.ebi.ac.uk/europepmc/webservices/rest/search"
                            f"?query={q}&resultType=core&format=json"))["resultList"]["result"]
    return _clean(res[0].get("abstractText", "")) if res else ""


def _from_crossref(doi: str) -> str:
    msg = json.loads(_fetch(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}"))["message"]
    return _clean(msg.get("abstract", ""))


def _from_openalex(doi: str) -> str:
    inv = json.loads(_fetch(f"https://api.openalex.org/works/doi:{doi}")).get("abstract_inverted_index")
    if not inv:
        return ""
    words = sorted((i, w) for w, idx in inv.items() for i in idx)
    return " ".join(w for _, w in words)


def _from_journal_page(doi: str) -> str:
    page = _fetch(f"https://doi.org/{doi}", browser=True)
    best = ""
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        name = re.search(r'(?:name|property)\s*=\s*"([^"]+)"', tag, re.I)
        content = re.search(r'content\s*=\s*"([^"]*)"', tag, re.I)
        if name and content and name.group(1).lower() in (
                "citation_abstract", "dc.description", "og:description", "description"):
            txt = _clean(content.group(1))
            if len(txt) > len(best):
                best = txt
    return best if len(best) >= MIN_SUMMARY_CHARS else ""


ABSTRACT_SOURCES = [   # (label shown on the card, lookup)
    ("Abstract from Europe PMC", _from_europepmc),
    ("Abstract from Crossref", _from_crossref),
    ("Abstract from OpenAlex", _from_openalex),
    ("Summary from the journal page (no abstract in PubMed)", _from_journal_page),
]


def fill_missing_abstracts(articles: list[dict]) -> None:
    """For papers PubMed has no abstract for, try other sources by DOI."""
    for a in articles:
        if a["abstract"] or not a["doi"]:
            continue
        for label, lookup in ABSTRACT_SOURCES:
            try:
                txt = lookup(a["doi"])
            except Exception as exc:
                print(f"  PMID {a['pmid']}: {lookup.__name__} failed ({exc})", file=sys.stderr)
                continue
            if txt:
                a["abstract"], a["abstract_source"] = [txt], label
                print(f"  PMID {a['pmid']}: no PubMed abstract; used {lookup.__name__}")
                break


# ------------------------------------------------------------------- parsing

def _text(el) -> str:
    """All text inside an element (keeps inline <i>, <sup> content), whitespace-normalized."""
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _date(article) -> str:
    """Prefer the electronic publication date, fall back to the journal issue date."""
    for ad in article.findall("Article/ArticleDate"):
        y, m, d = ad.findtext("Year"), ad.findtext("Month"), ad.findtext("Day")
        if y and m and d:
            return f"{y} {list(MONTHS)[int(m) - 1]} {int(d)}"
    pd = article.find("Article/Journal/JournalIssue/PubDate")
    if pd is not None:
        if pd.findtext("MedlineDate"):
            return pd.findtext("MedlineDate")
        parts = [pd.findtext("Year"), pd.findtext("Month"), pd.findtext("Day")]
        return " ".join(p.lstrip("0") if p and p.isdigit() and len(p) <= 2 else p
                        for p in parts if p)
    return ""


def parse_article(pa) -> dict:
    mc = pa.find("MedlineCitation")
    art = mc.find("Article")
    pmid = mc.findtext("PMID")

    title = _text(art.find("ArticleTitle")) or _text(art.find("VernacularTitle"))

    ta = (mc.findtext("MedlineJournalInfo/MedlineTA") or "").strip()
    journal = JOURNAL_NAMES.get(ta) or _tidy_journal(_text(art.find("Journal/Title")))

    authors = []
    for au in art.findall("AuthorList/Author"):
        if au.findtext("CollectiveName"):
            authors.append(_text(au.find("CollectiveName")))
        else:
            name = " ".join(p for p in (au.findtext("ForeName") or au.findtext("Initials"),
                                        au.findtext("LastName")) if p)
            if name:
                authors.append(name)

    abstract_parts = []
    for at in art.findall("Abstract/AbstractText"):
        txt = _text(at)
        if not txt:
            continue
        label = at.get("Label")
        abstract_parts.append(f"{label}: {txt}" if label else txt)

    doi = pmc = None
    for aid in pa.findall("PubmedData/ArticleIdList/ArticleId"):
        if aid.get("IdType") == "doi" and not doi:
            doi = (aid.text or "").strip()
        elif aid.get("IdType") == "pmc":
            pmc = (aid.text or "").strip()
    if not doi:
        for el in art.findall("ELocationID"):
            if el.get("EIdType") == "doi":
                doi = (el.text or "").strip()

    return {
        "pmid": pmid, "title": title, "journal": journal, "date": _date(mc),
        "authors": authors, "abstract": abstract_parts, "doi": doi or None, "pmc": pmc or None,
    }


# --------------------------------------------------------------- Teams card

def _md_escape(s: str) -> str:
    """Stop titles/abstracts from being read as Adaptive Card markdown."""
    return re.sub(r"([\\*_\[\]`~#>])", r"\\\1", s)


def build_card(a: dict, label: str | None = None) -> dict:
    body = []
    if label:
        body.append({"type": "TextBlock", "text": f"_{_md_escape(label)}_", "wrap": True,
                     "isSubtle": True, "size": "Small"})
    body.append({"type": "TextBlock", "text": _md_escape(a["title"]), "wrap": True,
                 "weight": "Bolder", "size": "Medium"})
    meta = f"_{_md_escape(a['journal'])}_" + (f" · {a['date']}" if a["date"] else "")
    body.append({"type": "TextBlock", "text": meta, "wrap": True, "spacing": "Small"})
    if a["authors"]:
        body.append({"type": "TextBlock", "text": _md_escape(", ".join(a["authors"])),
                     "wrap": True, "spacing": "Small", "size": "Small"})
    # One link: the journal's own page via DOI; PubMed only if the paper has no DOI.
    if a["doi"]:
        link = f"[Journal page](https://doi.org/{a['doi']})"
    else:
        link = f"[PubMed](https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/)"
    body.append({"type": "TextBlock", "text": link, "wrap": True})
    if a.get("abstract_source"):
        body.append({"type": "TextBlock", "text": f"_{a['abstract_source']}_", "wrap": True,
                     "isSubtle": True, "size": "Small"})
    for para in a["abstract"] or ["(No abstract found.)"]:
        body.append({"type": "TextBlock", "text": _md_escape(para), "wrap": True})
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4",
                "msteams": {"width": "Full"},
                "body": body,
            },
        }],
    }


def post_card(webhook: str, card: dict) -> None:
    data = json.dumps(card).encode("utf-8")
    req = urllib.request.Request(webhook, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                if r.status >= 300:
                    raise RuntimeError(f"HTTP {r.status}")
                return
        except Exception as exc:
            if attempt == 3:
                raise
            wait = 2 ** attempt * 5
            print(f"  post failed ({exc}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)


# --------------------------------------------------------------------- state

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STATE_KEEP_DAYS)).isoformat()
    for entries in state.values():
        # Prune in place: main() holds references to these dicts while it posts.
        for p in [p for p, t in entries.items() if t < cutoff]:
            del entries[p]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# --------------------------------------------------------------- local time

def new_york_now(now_utc: datetime | None = None) -> datetime:
    """Current US Eastern time (EDT from 2nd Sunday of March 2:00 to 1st Sunday of
    November 2:00, EST otherwise). Avoids needing a tz database on the machine."""
    now_utc = now_utc or datetime.now(timezone.utc)
    y = now_utc.year

    def nth_sunday(month: int, n: int) -> datetime:
        d = datetime(y, month, 1, tzinfo=timezone.utc)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    dst_start = nth_sunday(3, 2) + timedelta(hours=7)   # 2:00 EST = 07:00 UTC
    dst_end = nth_sunday(11, 1) + timedelta(hours=6)    # 2:00 EDT = 06:00 UTC
    offset = -4 if dst_start <= now_utc < dst_end else -5
    return now_utc.astimezone(timezone(timedelta(hours=offset)))


# ---------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print, don't post or save")
    ap.add_argument("--seed", action="store_true", help="mark current papers posted without posting")
    ap.add_argument("--test", metavar="SEARCH_KEY", help="post one labeled test card to that channel")
    ap.add_argument("--only", metavar="SEARCH_KEY", help="process just this search")
    ap.add_argument("--backfill", type=int, metavar="DAYS",
                    help="post every match from the last DAYS days, oldest first, even if "
                         "marked as posted (no per-run cap); then record them as posted")
    ap.add_argument("--repost", metavar="PMID",
                    help="post this already-posted paper again, to the channel it went to")
    ap.add_argument("--slots", metavar="HOURS",
                    help="only run if the current New York hour is in this comma list "
                         "(used by the scheduled workflow, e.g. 8,11,14,17,20)")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)   # live logs, even if the run is cancelled

    slot_id = None
    if args.slots:
        # GitHub drops or delays many cron triggers, so the workflow fires hourly and
        # each slot runs once, on the first trigger at or after its start hour.
        local = new_york_now()
        started = [h for h in sorted(int(h) for h in args.slots.split(",")) if h <= local.hour]
        if not started:
            print(f"New York time is {local:%H:%M}; before the first slot ({args.slots}). Skipping.")
            return 0
        slot_id = f"{local:%Y-%m-%d} {started[-1]:02d}:00"
        if slot_id in load_state().get("_slots_done", {}):
            print(f"New York time is {local:%H:%M}; slot {slot_id} already checked. Skipping.")
            return 0
        print(f"New York time is {local:%H:%M}; running check for slot {slot_id}.")

    global JOURNAL_NAMES
    JOURNAL_NAMES = journal_names()
    searches = json.loads(SEARCHES_FILE.read_text(encoding="utf-8"))
    state = load_state()
    now = datetime.now(timezone.utc).isoformat()
    failures = 0

    if args.repost:
        for s in searches:
            if args.repost in state.get(s["key"], {}):
                arts = fetch_articles([args.repost])
                fill_missing_abstracts(arts)
                post_card(os.environ[s["webhook_env"]], build_card(arts[0]))
                print(f"reposted PMID {args.repost} to {s['channel']}")
                return 0
        print(f"PMID {args.repost} was never posted; nothing to repost"); return 1

    for s in searches:
        key = s["key"]
        if args.only and key != args.only:
            continue
        if args.test and key != args.test:
            continue
        webhook = os.environ.get(s["webhook_env"])
        print(f"== {s['channel']} ({key})")

        pmids = search_pmids(search_query(s), args.backfill or LOOKBACK_DAYS)
        posted = state.setdefault(key, {})

        if args.test:
            if not pmids:
                print("  no recent papers to use as a test example"); return 1
            a = fetch_articles(pmids[:1])[0]
            fill_missing_abstracts([a])
            card = build_card(a, label="[TEST - PubMed alert script, please ignore]")
            if not webhook:
                print(f"  {s['webhook_env']} is not set"); return 1
            post_card(webhook, card)
            print(f"  posted test card using PMID {a['pmid']}")
            return 0

        backfilled = state.setdefault(f"{key}__backfilled", {})
        if args.backfill:
            new = [p for p in pmids if p not in backfilled]
            print(f"  backfill: {len(pmids)} papers from the last {args.backfill} days, "
                  f"{len(new)} not yet backfilled")
        else:
            new = [p for p in pmids if p not in posted]
            print(f"  {len(pmids)} in last {LOOKBACK_DAYS} days, {len(new)} not yet posted")

        if args.seed:
            for p in pmids:
                posted[p] = now
            continue
        if not new:
            continue

        if len(new) > MAX_POSTS_PER_RUN and not args.backfill:
            print(f"  capping at {MAX_POSTS_PER_RUN} posts this run")
            new = new[:MAX_POSTS_PER_RUN]

        articles = fetch_articles(new)
        fill_missing_abstracts(articles)
        articles.reverse()  # oldest first, so the newest ends up at the bottom of the channel
        for a in articles:
            if args.dry_run:
                # No journal names here: GitHub Actions logs are public.
                print(f"  - PMID {a['pmid']}: {len(a['authors'])} authors, "
                      f"doi={'yes' if a['doi'] else 'no'}, "
                      f"abstract={sum(len(p) for p in a['abstract'])} chars")
                continue
            if not webhook:
                print(f"  {s['webhook_env']} is not set; skipping posts"); failures += 1; break
            try:
                post_card(webhook, build_card(a))
                posted[a["pmid"]] = now
                if args.backfill:
                    backfilled[a["pmid"]] = now
                save_state(state)  # record each post right away, so a cancelled run loses nothing
                print(f"  posted PMID {a['pmid']}")
            except Exception as exc:
                failures += 1
                print(f"  FAILED PMID {a['pmid']}: {exc}", file=sys.stderr)
            # Teams throttles the Flow bot after ~25 quick posts, so backfills go slowly.
            time.sleep(BACKFILL_DELAY_S if args.backfill else POST_DELAY_S)

    if slot_id and not args.dry_run:
        state.setdefault("_slots_done", {})[slot_id] = now
    if not args.dry_run:
        save_state(state)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
