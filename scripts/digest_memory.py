#!/usr/bin/env python3
"""Searchable memory of every article the literature digest has reviewed.

Canonical data lives in the repository: the article records in
literature-monitor/digests/reviewed_articles.json ("articles", kept forever) and the review text inside
each digests/<date>.json. Each run loads them into an in-memory SQLite FTS5 index (BM25 ranking, Porter
stemming), so there is no database file to keep or back up and no cap on how far back it reaches.

Each record can carry PubMed's own keywords: the authors' keywords (present at publication) and MeSH
headings (added by the National Library of Medicine weeks to months later; refresh_pubmed() fills them in
on later runs). Records that could not be matched to PubMed or Crossref are marked "unverified": they are
still used to avoid repeats but are never offered as related reviews.

  python3 scripts/digest_memory.py search "levofloxacin liver injury"   # search past reviews
  python3 scripts/digest_memory.py stats
  python3 scripts/digest_memory.py backfill    # one-time: records for every past digest, matched to PubMed
  python3 scripts/digest_memory.py pages       # (re)write digests/<date>.html for every digest
Run from the repository root.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest_verify as dv  # noqa: E402

DIGESTS = Path("literature-monitor/digests")
MEMORY_FILE = DIGESTS / "reviewed_articles.json"
LINKABLE = ("pubmed", "crossref")

# generic words that would otherwise match half the archive
STOP = set("""
a an the of in and or for with to on by from at as is are was were be been being this that these those
its their than then into over under among between within without after before during versus vs via per
study studies trial trials analysis review reviews systematic meta cohort retrospective prospective
observational multicenter multicentre single center centre national report case cases series
children child pediatric paediatric paediatrics pediatrics infant infants neonate neonates neonatal
adolescent adolescents youth young adult adults patient patients people persons population
hospital hospitalized hospitalised clinical outcome outcomes associated association factors factor risk
new role use using used based results effect effects impact evaluation assessment experience update
year years month months day days united states usa data among high low increased decreased
""".split())


# ----------------------------------------------------------------------------- PubMed fields
def pubmed_terms(article: ET.Element) -> dict:
    """Author keywords and MeSH headings of one <PubmedArticle> element."""
    kws = [re.sub(r"\s+", " ", "".join(k.itertext())).strip() for k in article.iter("Keyword")]
    mesh = [(d.text or "").strip() for d in article.findall("MedlineCitation/MeshHeadingList/MeshHeading/DescriptorName")]
    return {"keywords": [k for k in dict.fromkeys(kws) if k], "mesh": [m for m in dict.fromkeys(mesh) if m]}


def norm_doi(d: str | None) -> str:
    return dv._norm_doi(d or "")


# ----------------------------------------------------------------------------- digest text
def load_blocks(digests_dir: Path = DIGESTS) -> dict[str, list[dict]]:
    """Article blocks of every saved digest, keyed by digest date (file name)."""
    out: dict[str, list[dict]] = {}
    for f in sorted(digests_dir.glob("20*.json")):
        try:
            content = json.loads(f.read_text(encoding="utf-8")).get("content") or ""
        except (OSError, ValueError):
            continue
        lines = content.splitlines()
        out[f.stem] = [{"title": a.title, "doi": norm_doi(a.doi_given), "anchor": dv.article_slug(a.title),
                        "text": "\n".join(lines[a.start:a.end])} for a in dv.find_articles(lines)]
    return out


def match_block(rec: dict, blocks: dict[str, list[dict]]) -> dict | None:
    pool = blocks.get(rec.get("digest_date") or "", [])
    doi = norm_doi(rec.get("doi"))
    for b in pool:
        if doi and b["doi"] == doi:
            return b
    scored = [(dv.similarity(b["title"], rec.get("title", "")), b) for b in pool]
    best = max(scored, key=lambda x: x[0], default=(0.0, None))
    return best[1] if best[0] >= 0.75 else None


def block_finding(text: str, limit: int = 600) -> str:
    m = re.search(r"\*\*Key Findings?:?\*\*:?\s*(.+)", text or "")
    s = m.group(1) if m else re.sub(r"\s+", " ", " ".join((text or "").splitlines()[3:]))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit].rsplit(" ", 1)[0] + "..." if len(s) > limit else s


def query_words(*texts: str, limit: int = 40) -> list[str]:
    seen: list[str] = []
    for t in texts:
        for w in re.findall(r"[a-z0-9]+", (t or "").lower()):
            if len(w) >= 3 and w not in STOP and not w.isdigit() and w not in seen:
                seen.append(w)
    return seen[:limit]


def same_paper(rec: dict, paper: dict) -> bool:
    if paper.get("pmid") and rec.get("pmid") == paper["pmid"]:
        return True
    d1, d2 = norm_doi(rec.get("doi")), norm_doi(paper.get("doi"))
    return bool(d1 and d1 == d2) or dv.similarity(rec.get("title", ""), paper.get("title", "")) >= 0.9


# ----------------------------------------------------------------------------- the index
class Memory:
    """Full-text index over all past article records (rebuilt per run; a few hundred ms)."""

    def __init__(self, records: list[dict], blocks: dict[str, list[dict]]):
        self.records = records
        self.blocks = [match_block(r, blocks) for r in records]
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE VIRTUAL TABLE a USING fts5(title, terms, finding, review, "
                        "tokenize='porter unicode61 remove_diacritics 2')")
        rows = []
        for i, (r, b) in enumerate(zip(records, self.blocks), start=1):
            terms = " ".join((r.get("keywords") or []) + (r.get("mesh") or []) +
                             [t.replace("-", " ") for t in r.get("topics") or []])
            rows.append((i, r.get("title", ""), terms, r.get("key_finding", ""), b["text"] if b else ""))
        self.db.executemany("INSERT INTO a(rowid, title, terms, finding, review) VALUES (?,?,?,?,?)", rows)

    @classmethod
    def load(cls, root: Path = Path(".")) -> "Memory":
        memory = json.loads((root / MEMORY_FILE).read_text(encoding="utf-8")) if (root / MEMORY_FILE).exists() else {}
        return cls(memory.get("articles", []), load_blocks(root / DIGESTS))

    def search(self, words: list[str], k: int = 10, linkable_only: bool = False, exclude=None) -> list[dict]:
        if not words:
            return []
        q = " OR ".join(f'"{w}"' for w in words)
        rows = self.db.execute("SELECT rowid, bm25(a, 5.0, 4.0, 2.0, 1.0) FROM a WHERE a MATCH ? ORDER BY 2 LIMIT 60", (q,))
        out: list[dict] = []
        for rowid, score in rows:
            r, b = self.records[rowid - 1], self.blocks[rowid - 1]
            if linkable_only and r.get("verified") not in LINKABLE:
                continue
            if exclude is not None and exclude(r):
                continue
            if any(dv.similarity(r.get("title", ""), o["title"]) >= 0.9 for o in out):
                continue   # the same paper reviewed twice: keep the first (best-ranked) one
            out.append({"index": rowid - 1, "score": round(-score, 2), "title": r.get("title", ""),
                        "journal": r.get("journal", ""), "digest_date": r.get("digest_date", ""),
                        "verified": r.get("verified", ""), "anchor": r.get("anchor") or (b["anchor"] if b else ""),
                        "summary": r.get("key_finding") or (block_finding(b["text"]) if b else ""),
                        "excerpt": block_finding(b["text"], 900) if b else ""})
            if len(out) == k:
                break
        return out

    def candidates(self, paper: dict, k: int = 5) -> list[dict]:
        """Past reviews most similar to a new paper (title + its PubMed keywords/MeSH + screen topics)."""
        s = paper.get("screen") or {}
        words = query_words(paper.get("title", ""), " ".join(paper.get("keywords") or []),
                            " ".join(paper.get("mesh") or []), " ".join(t.replace("-", " ") for t in s.get("topics") or []),
                            s.get("key_finding", ""))
        return self.search(words, k=k, linkable_only=True, exclude=lambda r: same_paper(r, paper))


# ----------------------------------------------------------------------------- PubMed refresh / backfill
def _efetch(pmids: list[str]) -> bytes:
    import generate_digest_local as L   # lazy: that module imports this one
    q = urllib.parse.urlencode({"db": "pubmed", "id": ",".join(pmids), "retmode": "xml", "tool": "sage-digest"})
    return L._get(f"{L.EUTILS}/efetch.fcgi?{q}", timeout=120)


def refresh_pubmed(records: list[dict], log=print, max_ids: int = 1000) -> int:
    """Fill in MeSH headings / keywords that PubMed added after a paper was first reviewed."""
    todo = [r["pmid"] for r in records if r.get("pmid") and not r.get("mesh")][-max_ids:]
    by_pmid = {r["pmid"]: r for r in records if r.get("pmid")}
    changed = 0
    for i in range(0, len(todo), 200):
        try:
            root = ET.fromstring(_efetch(todo[i:i + 200]))
        except Exception as exc:  # noqa: BLE001
            log(f"  memory: PubMed refresh failed ({type(exc).__name__}); continuing")
            return changed
        for art in root.iter("PubmedArticle"):
            r = by_pmid.get((art.findtext("MedlineCitation/PMID") or "").strip())
            t = pubmed_terms(art)
            if r is not None and (t["mesh"] and t["mesh"] != r.get("mesh") or t["keywords"] and not r.get("keywords")):
                r["mesh"] = t["mesh"] or r.get("mesh") or []
                r["keywords"] = r.get("keywords") or t["keywords"]
                changed += 1
        time.sleep(0.4)
    if changed:
        log(f"  memory: PubMed added MeSH/keywords to {changed} earlier records")
    return changed


def _esearch(term: str, retmax: int = 5) -> list[str]:
    import generate_digest_local as L
    q = urllib.parse.urlencode({"db": "pubmed", "term": term, "retmax": retmax, "retmode": "json", "tool": "sage-digest"})
    time.sleep(0.36)
    return json.loads(L._get(f"{L.EUTILS}/esearch.fcgi?{q}")).get("esearchresult", {}).get("idlist", [])


def _titles(pmids: list[str]) -> dict[str, str]:
    import generate_digest_local as L
    if not pmids:
        return {}
    q = urllib.parse.urlencode({"db": "pubmed", "id": ",".join(pmids), "retmode": "json", "tool": "sage-digest"})
    time.sleep(0.36)
    res = json.loads(L._get(f"{L.EUTILS}/esummary.fcgi?{q}")).get("result", {})
    return {p: res.get(p, {}).get("title", "") for p in pmids}


def find_pmid(rec: dict, alt_titles: tuple[str, ...] = ()) -> str | None:
    """PubMed id for a record: by DOI (only if the titles agree; old digests sometimes attached a real DOI
    of a different paper), else by title words (all of them, then the 5 most distinctive)."""
    titles = [t for t in dict.fromkeys((rec.get("title", ""), *alt_titles)) if t]
    sim = lambda t: max(dv.similarity(t, x) for x in titles)  # noqa: E731
    doi = norm_doi(rec.get("doi"))
    if doi.startswith("10.") and not dv._is_placeholder(doi):
        ids = _esearch(f"{doi}[aid]", 2)
        for p, t in _titles(ids).items():
            if sim(t) >= 0.6:
                return p
    for title in titles:
        words = [w for w in re.findall(r"[A-Za-z0-9]+", title) if len(w) >= 4 and w.lower() not in STOP]
        if len(words) < 3:
            continue
        distinctive = sorted(set(words), key=len, reverse=True)[:5]
        for term in (" AND ".join(f"{w}[ti]" for w in words[:10]), " AND ".join(f"{w}[tiab]" for w in distinctive)):
            ids = _esearch(term, 10)
            best = max(((sim(t), p) for p, t in _titles(ids).items()), default=(0.0, None))
            if best[0] >= 0.85:
                return best[1]
    return None


def crossref_ok(rec: dict) -> bool:
    doi = norm_doi(rec.get("doi"))
    if not doi.startswith("10.") or dv._is_placeholder(doi):
        return False
    msg = (dv.http_json(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}") or {}).get("message") or {}
    return any(dv.similarity(t, rec.get("title", "")) >= 0.75 for t in msg.get("title") or [])


def backfill(root: Path = Path("."), log=print) -> dict:
    """One-time: give every article in every saved digest a record, match each record to PubMed (PMID,
    keywords, MeSH), and mark the ones that cannot be found as unverified."""
    import generate_digest_local as L
    path = root / MEMORY_FILE
    memory = json.loads(path.read_text(encoding="utf-8"))
    recs = memory.setdefault("articles", [])
    blocks = load_blocks(root / DIGESTS)
    added = 0
    for date, pool in blocks.items():
        for b in pool:
            if any(r.get("digest_date") == date and ((b["doi"] and norm_doi(r.get("doi")) == b["doi"])
                                                      or dv.similarity(r.get("title", ""), b["title"]) >= 0.75) for r in recs):
                continue
            recs.append({"title": b["title"], "doi": f"https://doi.org/{b['doi']}" if b["doi"] else "", "journal": "",
                         "date": "", "topics": [], "key_finding": block_finding(b["text"]), "study_type": "other",
                         "digest_date": date, "source": "backfill"})
            added += 1
    log(f"backfill: {len(recs)} records ({added} added from digests that had none)")
    recs.sort(key=lambda r: r.get("digest_date") or "")
    for i, r in enumerate(recs, 1):
        b = match_block(r, blocks)
        if b:
            r["anchor"] = b["anchor"]
        if not r.get("pmid"):
            try:
                r["pmid"] = find_pmid(r, (b["title"],) if b else ()) or ""
            except Exception as exc:  # noqa: BLE001
                log(f"  {r.get('title', '')[:60]}: lookup failed ({type(exc).__name__})")
                r["pmid"] = ""
        if i % 25 == 0:
            log(f"  {i}/{len(recs)} looked up")
    pmids = [r["pmid"] for r in recs if r.get("pmid")]
    details = {}
    for i in range(0, len(pmids), 150):
        xml = _efetch(pmids[i:i + 150])
        for p in L.parse_pubmed(xml):
            details[p["pmid"]] = p
        time.sleep(0.4)
    for r in recs:
        p = details.get(r.get("pmid") or "")
        if p:
            r.update(keywords=p.get("keywords") or [], mesh=p.get("mesh") or [], pmcid=p.get("pmcid") or "")
            r["journal"] = r.get("journal") or p["journal"]
            r["date"] = r.get("date") or p["date"]
            if p.get("doi") and not norm_doi(r.get("doi")).startswith("10."):
                r["doi"] = f"https://doi.org/{p['doi']}"
            r["verified"] = "pubmed"
        else:
            r["pmid"] = ""
            r["verified"] = "crossref" if crossref_ok(r) else "unverified"
    path.write_text(json.dumps(memory, indent=2), encoding="utf-8")
    stats = Counter(r["verified"] for r in recs)
    log(f"backfill done: {dict(stats)}; with MeSH {sum(1 for r in recs if r.get('mesh'))}, "
        f"with author keywords {sum(1 for r in recs if r.get('keywords'))}, anchors {sum(1 for r in recs if r.get('anchor'))}")
    return dict(stats)


def write_pages(root: Path = Path("."), log=print) -> int:
    import generate_digest as g
    n = 0
    for f in sorted((root / DIGESTS).glob("20*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        data.setdefault("date", f.stem)
        g.write_digest_page(data)
        n += 1
    log(f"wrote {n} digest pages")
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="Search / maintain the digest's memory of past reviews")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=10)
    sub.add_parser("stats")
    sub.add_parser("backfill")
    sub.add_parser("pages")
    args = ap.parse_args()
    if args.cmd == "backfill":
        backfill()
    elif args.cmd == "pages":
        write_pages()
    else:
        mem = Memory.load()
        if args.cmd == "stats":
            recs = mem.records
            print(f"{len(recs)} records, digests {min((r.get('digest_date') or '~') for r in recs)} .. "
                  f"{max((r.get('digest_date') or '') for r in recs)}")
            print("verified:", dict(Counter(r.get("verified", "(not backfilled)") for r in recs)))
            print("with MeSH:", sum(1 for r in recs if r.get("mesh")), " with author keywords:",
                  sum(1 for r in recs if r.get("keywords")), " linked to digest text:", sum(1 for b in mem.blocks if b))
        else:
            for h in mem.search(query_words(args.query), k=args.k):
                print(f"{h['score']:6.2f}  {h['digest_date']}  {h['verified'] or '-':10} {h['title'][:100]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
