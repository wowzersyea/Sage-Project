#!/usr/bin/env python3
"""Bi-weekly literature digest written by a local model (default: Qwen4-35B-A3B on a vLLM server).

Replaces the single "search the web and write everything" Claude call in generate_digest.py with
a pipeline where every citation comes from PubMed and the model only writes review text:

  1. find      PubMed E-utilities, the digest's journal list, Entrez-date window = last 14 days
  2. screen    local model (no thinking) sorts each title+abstract into a digest section, scores it
  3. select    top papers per section (quotas below), previously reviewed papers skipped
  4. read      PubMed Central full text when free (body only, tables/figures/references removed,
               same preparation as digest_verify), otherwise the abstract
  5. review    local model (high thinking) writes each journal-club review; title, journal, date,
               DOI/PubMed links and access lines are filled from PubMed, not by the model;
               every number in a review is checked against its source; loops and missing
               sections are retried
  5b related   past reviews are searched (scripts/digest_memory.py: SQLite full-text index over every
               earlier digest, PubMed keywords/MeSH) and the local model keeps only directly related
               ones, which get a "Related past reviews" line linking to that digest
  6. brief     "This Fortnight in Brief" from the finished reviews, by the local model (high thinking;
               default) or Claude (headless Claude Code, no tools); dropped if it uses a number the
               reviews do not contain
  7. verify    digest_verify (Crossref / Europe PMC / Unpaywall), then the same JSON, HTML,
               archive manifest and reviewed-article memory as generate_digest.py

Run from the repository root:
  python3 scripts/generate_digest_local.py --out /tmp/digest-test      # dry run into a copy
  python3 scripts/generate_digest_local.py --publish                   # digest weeks only
  add --force to run outside a digest week; --editor none to skip the brief, --editor claude for a Claude brief.

Environment: DIGEST_LLM_URL (OpenAI-compatible chat endpoint, default http://127.0.0.1:8000/v1/chat/completions),
DIGEST_LLM_MODEL, DIGEST_EDITOR (local|claude|none), DIGEST_EDITOR_MODEL (claude only), DIGEST_CLAUDE_BIN.
Standard library + requests only (requests via digest_verify).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest_memory as DM  # noqa: E402  (searchable memory of past reviews)
import digest_verify as dv  # noqa: E402
import generate_digest as g  # noqa: E402  (save/HTML/manifest/memory helpers and the 14-day window)
from digest_verify import verify_digest  # noqa: E402

LLM_URL = os.environ.get("DIGEST_LLM_URL", "http://127.0.0.1:8000/v1/chat/completions")
LLM_MODEL = os.environ.get("DIGEST_LLM_MODEL", "Qwen/Qwen4-35B-A3B-FP8")
MODEL_LABEL = os.environ.get("DIGEST_MODEL_LABEL", "Qwen4-35B-A3B")
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = "sage-literature-digest/2.0 (local model pipeline; mailto:digest@sageproject.xyz)"
FULLTEXT_CHARS = 60000
FIRST_DIGEST_DAY = datetime(2026, 2, 9, tzinfo=timezone.utc)   # same parity rule as .github/workflows/weekly-digest.yml

# ----------------------------------------------------------------------------- PubMed queries
ID_TERMS = ('(infect*[tiab] OR antibiot*[tiab] OR antimicrob*[tiab] OR antibacter*[tiab] OR antifung*[tiab] '
            'OR antivir*[tiab] OR vaccin*[tiab] OR bacter*[tiab] OR virus*[tiab] OR viral[tiab] OR sepsis[tiab] '
            'OR fung*[tiab] OR pathogen*[tiab] OR outbreak*[tiab])')
DRUG_TERMS = ('(antibiot*[tiab] OR antimicrob*[tiab] OR antibacter*[tiab] OR antifung*[tiab] OR antivir*[tiab] '
              'OR vancomycin[tiab] OR aminoglycoside*[tiab] OR beta-lactam*[tiab] OR "Anti-Infective Agents"[MeSH Terms])')
PEDS = ('(child*[tiab] OR pediatric*[tiab] OR paediatric*[tiab] OR infant*[tiab] OR neonat*[tiab] '
        'OR adolescen*[tiab] OR newborn*[tiab] OR preterm[tiab])')
STEW = ('("antimicrobial stewardship"[MeSH Terms] OR stewardship[tiab] OR "antibiotic prescribing"[tiab] '
        'OR "antibiotic use"[tiab] OR "duration of therapy"[tiab] OR "de-escalation"[tiab])')
PK = '(pharmacokinetic*[tiab] OR pharmacodynamic*[tiab] OR "therapeutic drug monitoring"[tiab] OR dosing[tiab])'
NOT_ARTICLES = ' NOT (erratum[pt] OR "published erratum"[pt] OR "retraction of publication"[pt] OR comment[pt])'


def _j(*names: str) -> str:
    return "(" + " OR ".join(f'"{n}"[ta]' for n in names) + ")"


QUERIES = {
    "peds-id journals": _j("Pediatr Infect Dis J", "J Pediatric Infect Dis Soc"),
    "id journals (peds/stewardship/PK)": _j("Clin Infect Dis", "Open Forum Infect Dis", "Clin Microbiol Infect",
                                            "Emerg Infect Dis", "J Antimicrob Chemother", "JAC Antimicrob Resist",
                                            "Antimicrob Agents Chemother", "Int J Antimicrob Agents")
                                         + f" AND ({PEDS} OR {STEW} OR {PK} OR guideline[pt] OR \"practice guideline\"[pt])",
    "stewardship journal": _j("Antimicrob Steward Healthc Epidemiol"),
    "lancet id": _j("Lancet Infect Dis"),
    "pediatrics (ID)": _j("Pediatrics", "JAMA Pediatr") + f" AND {ID_TERMS}",
    "high impact (ID trials/guidelines)": _j("N Engl J Med", "JAMA", "Lancet") + f" AND {ID_TERMS} AND "
        '("randomized controlled trial"[pt] OR "clinical trial"[pt] OR guideline[pt] OR "practice guideline"[pt] '
        'OR "meta-analysis"[pt] OR cohort*[tiab])',
    "PK/dosing journals": _j("Clin Pharmacokinet", "Ther Drug Monit", "Pharmacotherapy", "Paediatr Drugs") + f" AND {DRUG_TERMS}",
    "MMWR": _j("MMWR Morb Mortal Wkly Rep"),
    "guidelines (any journal)": f'(guideline[pt] OR "practice guideline"[pt] OR "consensus statement"[tiab]) AND {ID_TERMS} AND {PEDS}',
}

JOURNAL_NAMES = {   # ISO abbreviation -> display name
    "Pediatr Infect Dis J": "Pediatric Infectious Disease Journal",
    "J Pediatric Infect Dis Soc": "Journal of the Pediatric Infectious Diseases Society",
    "Clin Infect Dis": "Clinical Infectious Diseases", "Open Forum Infect Dis": "Open Forum Infectious Diseases",
    "Clin Microbiol Infect": "Clinical Microbiology and Infection", "Emerg Infect Dis": "Emerging Infectious Diseases",
    "J Antimicrob Chemother": "Journal of Antimicrobial Chemotherapy", "JAC Antimicrob Resist": "JAC-Antimicrobial Resistance",
    "Antimicrob Agents Chemother": "Antimicrobial Agents and Chemotherapy",
    "Int J Antimicrob Agents": "International Journal of Antimicrobial Agents",
    "Antimicrob Steward Healthc Epidemiol": "Antimicrobial Stewardship & Healthcare Epidemiology",
    "Lancet Infect Dis": "Lancet Infectious Diseases", "Pediatrics": "Pediatrics", "JAMA Pediatr": "JAMA Pediatrics",
    "N Engl J Med": "New England Journal of Medicine", "JAMA": "JAMA", "Lancet": "Lancet",
    "Clin Pharmacokinet": "Clinical Pharmacokinetics", "Ther Drug Monit": "Therapeutic Drug Monitoring",
    "Pharmacotherapy": "Pharmacotherapy", "Paediatr Drugs": "Pediatric Drugs",
    "MMWR Morb Mortal Wkly Rep": "MMWR Morbidity and Mortality Weekly Report",
}

SECTIONS = [  # key, heading, quota, minimum relevance
    ("guideline", "## 📋 Guideline Updates", 3, 3),
    ("stewardship", "## 💊 Stewardship Highlights", 4, 3),
    ("peds_id", "## 🦠 Pediatric ID Studies", 9, 3),
    ("pkpd", "## 💉 PK/PD & Precision Dosing", 3, 3),
    ("general_id", "## 📰 Notable General ID", 3, 4),
    ("safety", "## ⚠️ Safety & Drug Updates", 2, 4),
]
MAX_ARTICLES = 22

# ----------------------------------------------------------------------------- http helpers
def _get(url: str, timeout: int = 60, tries: int = 3) -> bytes:
    last: Exception | None = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
                return r.read()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            time.sleep(3 * (i + 1))
    raise last  # type: ignore[misc]


def esearch(term: str, mindate: str, maxdate: str, retmax: int = 1000) -> list[str]:
    q = urllib.parse.urlencode({"db": "pubmed", "term": term + NOT_ARTICLES, "datetype": "edat", "mindate": mindate,
                                "maxdate": maxdate, "retmax": retmax, "retmode": "json", "tool": "sage-digest"})
    data = json.loads(_get(f"{EUTILS}/esearch.fcgi?{q}"))
    time.sleep(0.4)
    return list(data.get("esearchresult", {}).get("idlist", []))


def _month_name(m: str | None) -> str:
    if not m:
        return ""
    if m.isdigit():
        return datetime(2000, int(m), 1).strftime("%B")
    try:
        return datetime.strptime(m[:3], "%b").strftime("%B")
    except ValueError:
        return m


def parse_pubmed(xml_bytes: bytes) -> list[dict]:
    out = []
    for art in ET.fromstring(xml_bytes).iter("PubmedArticle"):
        pmid = (art.findtext("MedlineCitation/PMID") or "").strip()
        a = art.find("MedlineCitation/Article")
        if not pmid or a is None:
            continue
        title_el = a.find("ArticleTitle")
        title = re.sub(r"\s+", " ", "".join(title_el.itertext())).strip().rstrip(".") if title_el is not None else ""
        parts = []
        for ab in a.findall("Abstract/AbstractText"):
            text = re.sub(r"\s+", " ", "".join(ab.itertext())).strip()
            parts.append(f"{ab.get('Label')}: {text}" if ab.get("Label") else text)
        iso = a.findtext("Journal/ISOAbbreviation") or ""
        jtitle = a.findtext("Journal/Title") or iso
        ad = a.find("ArticleDate")
        pd = a.find("Journal/JournalIssue/PubDate")
        y, mth, d = ((ad.findtext("Year"), ad.findtext("Month"), ad.findtext("Day")) if ad is not None
                     else ((pd.findtext("Year"), pd.findtext("Month"), pd.findtext("Day")) if pd is not None else (None, None, None)))
        date = " ".join(x for x in (_month_name(mth), (d.lstrip("0") + ",") if d else "", y or "") if x).replace(" ,", ",")
        ids = {el.get("IdType"): (el.text or "").strip() for el in art.findall("PubmedData/ArticleIdList/ArticleId")}
        out.append({
            "pmid": pmid, "title": title, "abstract": "\n".join(parts), "iso": iso,
            "journal": JOURNAL_NAMES.get(iso, jtitle), "date": date or (y or ""),
            "doi": (ids.get("doi") or "").lower() or None, "pmcid": ids.get("pmc") or None,
            "pubtypes": [p.text for p in a.findall("PublicationTypeList/PublicationType") if p.text],
            **DM.pubmed_terms(art),
        })
    return out


def find_papers(mindate: str, maxdate: str, log=print) -> list[dict]:
    pmids: dict[str, list[str]] = {}
    for name, term in QUERIES.items():
        ids = esearch(term, mindate, maxdate)
        log(f"  pubmed {name}: {len(ids)}")
        for p in ids:
            pmids.setdefault(p, []).append(name)
    allids = list(pmids)
    papers = []
    for i in range(0, len(allids), 150):
        q = urllib.parse.urlencode({"db": "pubmed", "id": ",".join(allids[i:i + 150]), "retmode": "xml", "tool": "sage-digest"})
        papers += parse_pubmed(_get(f"{EUTILS}/efetch.fcgi?{q}", timeout=120))
        time.sleep(0.4)
    for p in papers:
        p["queries"] = pmids.get(p["pmid"], [])
    return papers


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (t or "").lower()).strip()


def previously_reviewed(memory: dict) -> tuple[set, set]:
    dois = {d.lower().strip() for d in memory.get("reviewed_dois", []) if d}
    dois |= {(a.get("doi") or "").lower().replace("https://doi.org/", "").strip() for a in memory.get("articles", [])}
    titles = {_norm(a.get("title", "")) for a in memory.get("articles", [])}
    return dois - {""}, titles - {""}


def already_reviewed(p: dict, memory: dict, seen_dois: set, seen_titles: set) -> bool:
    """Exact DOI/title, same PMID, or a near-identical title (catches re-worded repeats)."""
    if (p["doi"] and p["doi"] in seen_dois) or _norm(p["title"]) in seen_titles:
        return True
    return any(DM.same_paper(a, p) for a in memory.get("articles", []))


# ----------------------------------------------------------------------------- model calls
def llm(messages: list[dict], mode: str, max_tokens: int, timeout: int = 1800) -> dict:
    """mode: 'nothink' or a reasoning_effort level ('low' | 'medium' | 'high')."""
    body = {"model": LLM_MODEL, "messages": messages, "max_tokens": max_tokens}
    if mode == "nothink":
        body.update(chat_template_kwargs={"enable_thinking": False}, temperature=0.7, top_p=0.8, top_k=20, presence_penalty=1.5)
    else:
        body.update(chat_template_kwargs={"reasoning_effort": mode}, temperature=1.0, top_p=0.95, top_k=20)
    req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    ch = d["choices"][0]
    return {"text": ch["message"].get("content") or "", "finish": ch.get("finish_reason"),
            "seconds": round(time.time() - t0, 1), "out_tokens": (d.get("usage") or {}).get("completion_tokens")}


def wait_for_llm(minutes: int = 25, log=print) -> None:
    health = LLM_URL.split("/v1/")[0] + "/health"
    for i in range(minutes * 4):
        try:
            with urllib.request.urlopen(health, timeout=10) as r:
                if r.status == 200:
                    return
        except Exception:  # noqa: BLE001
            pass
        if i == 0:
            log(f"  waiting for the model server at {health} ...")
        time.sleep(15)
    raise SystemExit(f"model server not healthy after {minutes} min: {health}")


SCREEN_SYSTEM = ("You triage new journal articles for a bi-weekly literature digest read by pediatric infectious disease "
                 "physicians and antimicrobial stewardship pharmacists. Judge only from the title and abstract given. "
                 "Output ONLY a JSON object.")
SCREEN_USER = """Keys:
  "section": one of
     guideline   = new clinical practice guideline, consensus statement or formal recommendations relevant to pediatric ID or stewardship
     stewardship = antimicrobial or diagnostic stewardship, prescribing quality, antibiotic duration / de-escalation / IV-to-oral studies (adult or pediatric)
     peds_id     = original research or a systematic review about infections, vaccines or anti-infectives in children or neonates
     pkpd        = antimicrobial pharmacokinetics / pharmacodynamics, therapeutic drug monitoring, dosing (especially pediatric or neonatal)
     general_id  = high-impact infectious disease research not specific to children but relevant to a pediatric ID physician (major trials, outbreaks, resistance)
     safety      = drug safety communications, new resistance alerts, shortages
     skip        = not relevant to this audience, basic science without a clinical angle, veterinary, a single adult case report, or no findings (erratum, commentary without data)
  "relevance": 0-5 for this audience (5 = every pediatric ID physician should know this)
  "practice_impact": "practice-changing" | "practice-informing" | "hypothesis-generating" | "none"
  "study_type": rct | cohort | case-control | cross-sectional | case-series | case-report | systematic-review | meta-analysis | narrative-review | guideline | consensus | surveillance | pk-study | modeling | other
  "pediatric": true | false
  "key_finding": one sentence of at most 30 words, only what the abstract says
  "topics": 3-6 specific lowercase hyphenated tags (e.g. "group-a-streptococcus", "neonatal-sepsis", "vancomycin-auc")

TITLE: {title}
JOURNAL: {journal}
PUBLICATION TYPES: {pubtypes}
ABSTRACT: {abstract}"""


def screen(p: dict) -> dict:
    if not p["abstract"] and "MMWR" not in p["iso"]:
        return {"section": "skip", "relevance": 0, "why": "no abstract"}
    msgs = [{"role": "system", "content": SCREEN_SYSTEM},
            {"role": "user", "content": SCREEN_USER.format(title=p["title"], journal=p["journal"], pubtypes=", ".join(p["pubtypes"]),
                                                           abstract=(p["abstract"] or "(none)")[:6000])}]
    for _ in range(2):
        try:
            r = llm(msgs, "nothink", 600, timeout=300)
            t = r["text"]
            d = json.loads(t[t.find("{"): t.rfind("}") + 1])
            d["relevance"] = int(d.get("relevance") or 0)
            if d.get("section") not in {s[0] for s in SECTIONS} | {"skip"}:
                d["section"] = "skip"
            return d
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"[:200]
    return {"section": "skip", "relevance": 0, "why": f"screen failed: {err}"}


STRENGTH = {"rct": 6, "meta-analysis": 6, "systematic-review": 5, "guideline": 5, "consensus": 4, "cohort": 4,
            "case-control": 3, "pk-study": 3, "surveillance": 3, "cross-sectional": 3, "modeling": 2,
            "case-series": 2, "narrative-review": 1, "case-report": 0, "other": 1}
IMPACT_RANK = {"practice-changing": 3, "practice-informing": 2, "hypothesis-generating": 1, "none": 0}


def select(papers: list[dict], limit: int = MAX_ARTICLES) -> list[dict]:
    chosen = []
    for key, _heading, quota, min_rel in SECTIONS:
        pool = [p for p in papers if p["screen"].get("section") == key and p["screen"].get("relevance", 0) >= min_rel
                and not (p["screen"].get("study_type") == "case-report" and p["screen"].get("relevance", 0) < 5)]
        pool.sort(key=lambda p: (p["screen"]["relevance"], IMPACT_RANK.get(p["screen"].get("practice_impact"), 0),
                                 bool(p["pmcid"]), STRENGTH.get(p["screen"].get("study_type"), 1)), reverse=True)
        chosen += pool[:quota]
    chosen.sort(key=lambda p: p["screen"]["relevance"], reverse=True)
    return chosen[:limit]


# ----------------------------------------------------------------------------- full text
def pmc_body(pmcid: str) -> str | None:
    """PMC full text body as digest_verify prepares it (tables, figures and reference list removed)."""
    q = urllib.parse.urlencode({"db": "pmc", "id": pmcid.replace("PMC", ""), "rettype": "xml", "tool": "sage-digest"})
    try:
        xml = _get(f"{EUTILS}/efetch.fcgi?{q}", timeout=120).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None
    time.sleep(0.4)
    if "<body" not in xml:
        return None
    body = xml[xml.find("<body"):]
    body = re.sub(r"<(table-wrap|fig|ref-list)[\s\S]*?</\1>", " ", body)
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))).strip()
    return text[:FULLTEXT_CHARS] if len(text) > 2000 else None


# ----------------------------------------------------------------------------- review
REVIEW_SYSTEM = ("You write journal-club reviews of new papers for a bi-weekly literature digest read by pediatric infectious "
                 "disease physicians, scientists and antimicrobial stewardship pharmacists. They expect rigorous, critical "
                 "analysis with the actual numbers.")
REVIEW_USER = """Review the paper below for the digest's "{section}" section.

Write ONLY these markdown bullet lines, in this order, with no title and no preamble:
- **Design:** study type, sample size with demographics, setting (single or multicenter, country), period of data collection
- **Background:** 2-3 sentences: the gap this addresses and the status quo before it
- **Methods:** inclusion/exclusion, primary and secondary endpoints, statistical approach (model, adjustment, sensitivity analyses), follow-up. RCTs: randomization, blinding, ITT vs per-protocol. Observational: how confounding was handled
- **Key Findings:** primary outcome with effect size, 95% CI and p-value; secondary outcomes that matter; notable subgroups; absolute numbers (e.g. 14/402, NNT)
- **Discussion:** how the findings compare with prior work, using only comparisons the paper itself makes; whether they confirm or challenge current practice
- **Limitations:** specific threats (selection, generalizability, confounding, power, measurement) and which ones genuinely threaten the conclusions
- **Clinical Implications:** what a pediatric ID physician or stewardship program should do differently, labelled practice-changing, practice-informing or hypothesis-generating

For a systematic review, meta-analysis, guideline or consensus statement, replace Methods and Key Findings with:
- **Methods:** search strategy, databases and dates, inclusion criteria, risk-of-bias tool, evidence grading (e.g. GRADE), consensus method
- **PICO Questions & Recommendations:** every clinical question the paper addresses, each as
  **Q1:** the question / **Recommendation:** the statement / **Strength / Quality:** the grading / **Supporting data:** key numbers

Rules: use only facts stated in the source below. Report numbers exactly as written there. If something is not reported, write "not reported" instead of guessing. Never name other studies, trials, scores or guidelines unless the source names them. {length}
End with one final line exactly like: IMPACT: practice-informing   (or practice-changing, or hypothesis-generating)

TITLE: {title}
JOURNAL: {journal}
SOURCE: {source_label}

{source}"""

LABELS = ("Design", "Background", "Methods", "Key Findings", "PICO", "Discussion", "Limitations", "Clinical Implications")
NUM_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![\w])")
CI_AFTER = re.compile(r"\s?%\s?(CI|confidence)", re.I)
GROUPED = re.compile(r"(?<![\d.,])(\d{1,3})((?:[    ]\d{3})+)(?!\d)")   # "13 000", "$122 957"
TENS = {w: 10 * i for i, w in enumerate(["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]) if w}
UNITS = {w: i for i, w in enumerate(["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]) if w}
TEENS = {w: 11 + i for i, w in enumerate(["eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"])}
WORDNUM = re.compile(r"\b(" + "|".join(TENS) + r")(?:[- ](" + "|".join(UNITS) + r"))?\b|\b(" + "|".join(TEENS) + r")\b", re.I)


def numbers(s: str) -> list[str]:
    out = []
    for m in NUM_RE.finditer(s):
        v = m.group(1).replace(",", "")
        if v.isdigit() and (int(v) <= 10 or 1990 <= int(v) <= 2035):
            continue   # small counts and years: too common to tell anything
        if v == "95" and CI_AFTER.match(s, m.end()):
            continue   # "95% CI" (often "no 95% CI reported")
        out.append(v.rstrip("0").rstrip(".") if "." in v else v)
    return out


def source_numbers(source: str) -> set[str]:
    """Numbers in the source, also counting space-grouped thousands and spelled-out 11-99 ("Thirty-two patients")."""
    found = set(numbers(source)) | set(numbers(GROUPED.sub(lambda m: m.group(1) + re.sub(r"\D", "", m.group(2)), source)))
    for m in WORDNUM.finditer(source):
        found.add(str(TEENS[m.group(3).lower()] if m.group(3) else TENS[m.group(1).lower()] + UNITS.get((m.group(2) or "").lower(), 0)))
    return found


def untraced_numbers(text: str, source: str) -> list[str]:
    """Numbers in a review that are neither in the source nor a sum, difference or percentage of two that are."""
    src = source_numbers(source)
    rv = numbers(text)
    known = sorted({float(n) for n in rv if n in src})

    def derived(n: str) -> bool:
        x = float(n)
        for a in known:
            for b in known:
                if abs(a + b - x) < 1e-6 or (a > b and abs(a - b - x) < 1e-6):
                    return True
                if 0 < a < b and x <= 100 and (round(100 * a / b) == x or round(100 * a / b, 1) == x):
                    return True
        return False
    return [n for n in rv if n not in src and not derived(n)]


def repetition_ratio(text: str) -> float:
    w = text.split()
    if len(w) < 60:
        return 0.0
    grams = [" ".join(w[i:i + 4]) for i in range(len(w) - 3)]
    return 1 - len(set(grams)) / len(grams)


def clean_review(text: str) -> tuple[str, str]:
    impact = ""
    m = re.search(r"^\s*IMPACT:\s*([a-z-]+)", text, re.M | re.I)
    if m:
        impact = m.group(1).lower()
        text = text[:m.start()] + text[m.end():]
    start = text.find("- **")
    text = text[start:] if start >= 0 else text
    return text.strip(), impact


def review_problems(text: str, finish: str | None, source: str) -> list[str]:
    probs = []
    if finish == "length":
        probs.append("hit max_tokens")
    if repetition_ratio(text) >= 0.3:
        probs.append("repetition loop")
    if sum(1 for lab in LABELS if f"**{lab}" in text) < 4:
        probs.append("missing sections")
    unt = untraced_numbers(text, source)
    if unt:
        probs.append(f"{len(unt)} numbers not in source")
    return probs


def write_review(p: dict, section_title: str, log=print) -> dict:
    full = p.get("fulltext")
    source = full or (p["abstract"] or "")
    msgs = [{"role": "system", "content": REVIEW_SYSTEM}, {"role": "user", "content": REVIEW_USER.format(
        section=section_title, title=p["title"], journal=p["journal"],
        source_label=("PubMed Central full text (body; tables, figures and references removed)" if full
                      else "abstract only (the full text is not freely available)"),
        length=("Aim for 300-600 words." if full else "Keep to what the abstract supports, 150-300 words; write \"not reported\" for parts the abstract does not cover."),
        source=source)}]
    attempts = []
    best = None
    for mode in ("high", "high", "nothink"):   # retry once, then fall back to no-thinking (no loops seen there)
        try:
            r = llm(msgs, mode, 12000 if mode != "nothink" else 3000)
        except Exception as exc:  # noqa: BLE001
            attempts.append({"mode": mode, "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        text, impact = clean_review(r["text"])
        probs = review_problems(text, r["finish"], source)
        unt = untraced_numbers(text, source)
        attempts.append({"mode": mode, "seconds": r["seconds"], "out_tokens": r["out_tokens"], "problems": probs,
                         "untraced": unt})
        cand = {"text": text, "impact": impact, "untraced": unt, "problems": probs, "mode": mode}
        if best is None or len(probs) < len(best["problems"]):
            best = cand
        if not probs:
            break
        log(f"    retry {p['pmid']} after {mode}: {', '.join(probs)}")
    if best is None or "repetition loop" in best["problems"] or "missing sections" in best["problems"]:
        return {"ok": False, "attempts": attempts}
    return {"ok": True, "attempts": attempts, **best}


def article_block(p: dict) -> str:
    free = bool(p.get("fulltext"))
    links = [f"[DOI](https://doi.org/{p['doi']})"] if p.get("doi") else []
    links.append(f"[PubMed](https://pubmed.ncbi.nlm.nih.gov/{p['pmid']}/)")
    lines = [f"**{'🔓' if free else '🔒'} {p['title']}**",
             f"*{p['journal']}*, {p['date']} | " + " | ".join(links),
             f"**PDF:** https://pmc.ncbi.nlm.nih.gov/articles/{p['pmcid']}/" if free else "**PDF:** Paywalled",
             "- **Access:** " + ("OPEN ACCESS (PubMed Central full text)" if free else "PAYWALLED"),
             p["review"]["text"]]
    if p.get("related"):
        lines.append(related_line(p["related"]))
    unt = p["review"].get("untraced") or []
    if unt:
        shown = ", ".join(dict.fromkeys(f"{int(n):,}" if n.isdigit() else n for n in unt))
        lines += ["", f"> ⚠️ Number check: {shown} could not be matched to the source text; verify before citing."]
    if not free:
        lines += ["", "[PAYWALL: Abstract only reviewed — full methods/results analysis unavailable]"]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- related past reviews
RELATED_SYSTEM = ("You link new journal articles to earlier reviews in the same literature digest. You are strict: "
                  "a link must help a reader who remembers the earlier review read the new one.")
RELATED_USER = """NEW ARTICLE
Title: {title}
Key finding: {finding}
Review excerpt: {excerpt}

EARLIER REVIEWS (from past digests)
{candidates}

Which earlier reviews are directly related to the new article: the same specific question, drug, vaccine,
pathogen and syndrome, intervention, or exposure in the same population, so that knowing one changes how you
read the other? Sharing only a broad area (stewardship, vaccines, sepsis, children with cancer) is NOT enough.
Pick at most 2; picking none is normal.
For each pick, write one sentence of at most 30 words saying how the new article relates to the earlier one
(for example: confirms it, contradicts it, extends it to adults or to a new setting, same drug but a different
adverse effect). Use only facts stated above. Do not use any numbers.
Return JSON only: {{"related": [{{"id": 1, "how": "..."}}]}}"""


def _fmt_day(iso: str) -> str:
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%B %-d, %Y")
    except ValueError:
        return iso


def find_related(p: dict, cands: list[dict], log=print) -> list[dict]:
    """cands: Memory.candidates(p), looked up in the main thread (the SQLite index is single-threaded)."""
    if not cands:
        return []
    listing = "\n".join(f"[{i}] {c['title']} ({c['journal'] or 'journal not recorded'}; digest of {_fmt_day(c['digest_date'])})\n"
                        f"    Summary: {c['summary'][:500]}" for i, c in enumerate(cands, 1))
    prompt = RELATED_USER.format(title=p["title"], finding=(p.get("screen") or {}).get("key_finding", ""),
                                 excerpt=re.sub(r"\s+", " ", p["review"]["text"])[:1500], candidates=listing)
    try:
        r = llm([{"role": "system", "content": RELATED_SYSTEM}, {"role": "user", "content": prompt}], "nothink", 600)
        txt = r["text"]
        data = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
    except Exception as exc:  # noqa: BLE001
        log(f"   related {p['pmid']}: no answer ({type(exc).__name__})")
        return []
    out = []
    for item in (data.get("related") or [])[:2]:
        try:
            c = cands[int(item.get("id")) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        how = re.sub(r"\s+", " ", str(item.get("how") or "")).strip()
        if not how or re.search(r"\d", how) or len(how.split()) > 45 or any(o["index"] == c["index"] for o in out):
            continue   # numbers are not allowed in the sentence; drop rather than risk an invented one
        out.append({**{k: c[k] for k in ("index", "title", "digest_date", "anchor", "score")}, "how": how})
    return out


def related_line(related: list[dict]) -> str:
    parts = []
    for r in related:
        title = r["title"].replace("[", "(").replace("]", ")")
        anchor = f"#{r['anchor']}" if r.get("anchor") else ""
        how = r["how"].rstrip(".")
        parts.append(f"[{title}](digests/{r['digest_date']}.html{anchor}) (digest of {_fmt_day(r['digest_date'])}): {how}.")
    return "- **Related past reviews:** " + " ".join(parts)


# ----------------------------------------------------------------------------- brief
BRIEF_PROMPT = """Below is a finished literature digest for pediatric infectious disease physicians and stewardship pharmacists.
Write "This Fortnight in Brief": 4-7 markdown bullets ("- ") on the most important findings, each naming its paper in bold.
Use only facts and numbers that appear in the digest; add no outside knowledge. At most 180 words. Return only the bullets.

{digest}"""


BRIEF_SYSTEM = "You are a careful medical editor. You never add facts."


def brief_problems(text: str, digest: str) -> list[str]:
    bullets = [ln for ln in text.splitlines() if ln.startswith("- ")]
    probs = []
    if not 3 <= len(bullets) <= 8:
        probs.append(f"{len(bullets)} bullets")
    if len(text.split()) > 260:
        probs.append(f"{len(text.split())} words")
    if repetition_ratio(text) >= 0.3:
        probs.append("repetition loop")
    unt = untraced_numbers(text, digest)
    if unt:
        probs.append(f"numbers not in the digest {unt[:5]}")
    return probs


def local_brief(digest: str, log=print) -> str | None:
    """The local model writes the brief (high thinking); one retry, then no brief."""
    msgs = [{"role": "system", "content": BRIEF_SYSTEM}, {"role": "user", "content": BRIEF_PROMPT.format(digest=digest)}]
    for attempt in (1, 2):
        try:
            r = llm(msgs, "high", 12000)
        except Exception as exc:  # noqa: BLE001
            log(f"  brief: {MODEL_LABEL} call failed ({type(exc).__name__})")
            continue
        text = r["text"].strip()
        start = text.find("- ")
        text = text[start:].strip() if start >= 0 else ""
        probs = (["hit max_tokens"] if r["finish"] == "length" else []) + brief_problems(text, digest)
        if not probs:
            log(f"  brief: ok ({r['seconds']} s, attempt {attempt})")
            return text
        log(f"  brief: attempt {attempt} rejected: {'; '.join(probs)}")
    return None


def claude_brief(digest: str, log=print) -> str | None:
    binary = os.environ.get("DIGEST_CLAUDE_BIN") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    if not Path(binary).exists():
        log("  brief: claude CLI not found, skipped")
        return None
    with tempfile.TemporaryDirectory() as cfg:
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        env.update(CLAUDE_CONFIG_DIR=cfg, MAX_THINKING_TOKENS="0")   # empty config: no CLAUDE.md, memory or hooks
        try:
            p = subprocess.run([binary, "-p", "--model", os.environ.get("DIGEST_EDITOR_MODEL", "claude-sonnet-4-6"), "--tools", "",
                                "--system-prompt", BRIEF_SYSTEM,
                                "--settings", '{"disableAllHooks": true, "alwaysThinkingEnabled": false}',
                                "--no-session-persistence", "--output-format", "json"],
                               input=BRIEF_PROMPT.format(digest=digest), capture_output=True, text=True, timeout=600, env=env, cwd=cfg)
            d = json.loads(p.stdout)
        except Exception as exc:  # noqa: BLE001
            log(f"  brief: claude failed ({type(exc).__name__}), skipped")
            return None
    text = (d.get("result") or "").strip()
    if d.get("is_error") or not text.startswith("-"):
        log(f"  brief: unusable reply, skipped ({text[:80]!r})")
        return None
    probs = brief_problems(text, digest)
    if probs:
        log(f"  brief: rejected ({'; '.join(probs)}), skipped")
        return None
    return text


# ----------------------------------------------------------------------------- assemble
def assemble(selected: list[dict], stats: dict, brief: str | None, brief_by: str = MODEL_LABEL) -> str:
    today, start = g.today.strftime("%B %d, %Y"), g.digest_start.strftime("%B %d, %Y")
    out = [f"# 📚 Literature Digest: {g.date_range}", "",
           f"*Bi-weekly digest generated {today}. Articles limited to publications added to PubMed from {start} to {today}.*", ""]
    if brief:
        out += ["## 🔎 This Fortnight in Brief", "", brief, ""]
    out += ["---", "", "## 🚨 Practice-Changing / Action Required", ""]
    changing = [p for p in selected if p["review"].get("impact") == "practice-changing"
                and p["screen"].get("practice_impact") == "practice-changing"]
    if changing:
        out += [f"- **{p['title']}** ({p['journal']}): {p['screen'].get('key_finding', '')} Full review below." for p in changing]
    else:
        out.append("No practice-changing publications identified this period.")
    out.append("")
    for key, heading, _q, _m in SECTIONS:
        out += [heading, ""]
        items = [p for p in selected if p["screen"]["section"] == key]
        if not items:
            out += ["No significant publications identified this period.", ""]
        for p in items:
            out += [article_block(p), ""]
    out += ["---", "",
            f"*How this digest was made: a PubMed search of the digest's journal list found {stats['found']} new records; "
            f"{stats['screened']} were screened and {len(selected)} reviewed ({stats['fulltext']} from PubMed Central full text, "
            f"the rest from the abstract). Reviews were written on the Spark by {MODEL_LABEL}; titles, journals, dates and links "
            f"come from PubMed, and every number in a review was checked against its source. Related past reviews were "
            f"found by searching every earlier digest and kept only when {MODEL_LABEL} judged them directly related."
            + (f" The brief was written by {brief_by} from the finished reviews." if brief else "") + "*"]
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- main
def is_digest_week(now: datetime) -> bool:
    return ((int(now.timestamp()) // 604800) - (int(FIRST_DIGEST_DAY.timestamp()) // 604800)) % 2 == 0


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=180, check=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", help="dry run: write into a copy of literature-monitor/ under this directory")
    ap.add_argument("--publish", action="store_true", help="commit and push literature-monitor/ after saving")
    ap.add_argument("--force", action="store_true", help="run even if this is not a digest week")
    ap.add_argument("--editor", default=os.environ.get("DIGEST_EDITOR", "local"), choices=["local", "claude", "none"],
                    help="who writes 'This Fortnight in Brief': the local model (default), Claude, or nobody")
    ap.add_argument("--max-articles", type=int, default=MAX_ARTICLES)
    ap.add_argument("--screen-workers", type=int, default=4)
    ap.add_argument("--review-workers", type=int, default=3)
    args = ap.parse_args()
    g._configure_stdio_utf8()
    log = lambda m: print(m, flush=True)  # noqa: E731
    repo = Path(__file__).resolve().parent.parent

    if not args.force and not is_digest_week(datetime.now(timezone.utc)):
        log("not a digest week (same every-other-week rule as the old workflow); nothing to do")
        return 0
    if args.publish and args.out:
        raise SystemExit("--publish and --out are exclusive")
    work = repo
    if args.out:
        work = Path(args.out).resolve()
        work.mkdir(parents=True, exist_ok=True)
        if (work / "literature-monitor").exists():
            shutil.rmtree(work / "literature-monitor")
        shutil.copytree(repo / "literature-monitor", work / "literature-monitor")
    elif args.publish:
        git(repo, "pull", "-q", "--rebase", "--autostash")
    os.chdir(work)   # generate_digest's helpers use paths relative to the repository root

    t0 = time.time()
    mindate, maxdate = g.digest_start.strftime("%Y/%m/%d"), g.today.strftime("%Y/%m/%d")
    log(f"digest {g.date_range} -> {work}")
    wait_for_llm(log=log)
    memory = g.load_memory()
    seen_dois, seen_titles = previously_reviewed(memory)
    DM.refresh_pubmed(memory.get("articles", []), log=log)
    mem = DM.Memory(memory.get("articles", []), DM.load_blocks())
    log(f"   memory: {len(mem.records)} past reviews indexed, "
        f"{sum(1 for r in mem.records if r.get('verified') in DM.LINKABLE)} linkable")

    log("1. PubMed")
    papers = find_papers(mindate, maxdate, log=log)
    fresh = [p for p in papers if not already_reviewed(p, memory, seen_dois, seen_titles)]
    log(f"   {len(papers)} records, {len(papers) - len(fresh)} already reviewed")

    log(f"2. screening {len(fresh)} with {MODEL_LABEL} (no thinking)")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.screen_workers) as pool:
        for p, s in zip(fresh, pool.map(screen, fresh)):
            p["screen"] = s
    by_section = {}
    for p in fresh:
        by_section[p["screen"]["section"]] = by_section.get(p["screen"]["section"], 0) + 1
    log(f"   sections: {by_section}")

    selected = select(fresh, args.max_articles)
    log(f"3. selected {len(selected)}")

    log("4. full text")
    for p in selected:
        p["fulltext"] = pmc_body(p["pmcid"]) if p.get("pmcid") else None
    log(f"   PubMed Central full text for {sum(1 for p in selected if p['fulltext'])}/{len(selected)}")

    log(f"5. reviews ({MODEL_LABEL}, high thinking, {args.review_workers} at a time)")
    titles = {k: h.split(" ", 2)[2] for k, h, _q, _m in SECTIONS}

    def work_one(p):
        r = write_review(p, titles[p["screen"]["section"]], log=log)
        log(f"   {p['pmid']} {'ok ' if r['ok'] else 'DROPPED'} {p['title'][:70]} "
            f"[{', '.join(a.get('mode', '?') + ('' if not a.get('problems') else '!' ) for a in r['attempts'])}]")
        return r
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.review_workers) as pool:
        for p, r in zip(selected, pool.map(work_one, selected)):
            p["review"] = r
    dropped = [p for p in selected if not p["review"]["ok"]]
    selected = [p for p in selected if p["review"]["ok"]]
    if len(selected) < 5:
        log(f"only {len(selected)} reviews succeeded; not saving a digest")
        return 1

    log(f"5b. related past reviews ({MODEL_LABEL}, no thinking)")
    for p in selected:
        p["related"] = []
    try:   # optional: a failure here must never stop the digest
        cands = [mem.candidates(p, k=5) for p in selected]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.review_workers) as pool:
            for p, rel in zip(selected, pool.map(lambda pc: find_related(pc[0], pc[1], log=log), zip(selected, cands))):
                p["related"] = rel
        log(f"   {sum(1 for p in selected if p['related'])}/{len(selected)} reviews linked to "
            f"{sum(len(p['related']) for p in selected)} past reviews")
    except Exception as exc:  # noqa: BLE001
        log(f"   related step failed ({type(exc).__name__}: {exc}); publishing without related links")

    stats = {"found": len(papers), "screened": len(fresh), "fulltext": sum(1 for p in selected if p["fulltext"])}
    content = assemble(selected, stats, None)
    brief, brief_by = None, {"local": MODEL_LABEL, "claude": "Claude"}.get(args.editor)
    if brief_by:
        log(f"6. brief ({brief_by})")
        brief = (local_brief if args.editor == "local" else claude_brief)(content, log=log)
        if brief:
            content = assemble(selected, stats, brief, brief_by)

    log("7. verify + save")
    # The window is "added to PubMed in the last 14 days"; many journals reach PubMed 2-5 weeks after online
    # publication, so only flag papers first published well before that (digest_verify adds 7 days of grace).
    content, report = verify_digest(content, memory, client=None,
                                    window_start=(g.digest_start - timedelta(days=28)).strftime("%Y-%m-%d"))
    if report.get("articles") != len(selected):
        log(f"   WARNING: digest_verify parsed {report.get('articles')} articles, expected {len(selected)}")
    report["local_pipeline"] = {
        "model": LLM_MODEL, "editor": args.editor if brief else "none", "pubmed_records": len(papers), "screened": len(fresh),
        "sections_screened": by_section, "reviewed": len(selected), "dropped": [p["pmid"] for p in dropped],
        "fulltext": stats["fulltext"], "minutes": round((time.time() - t0) / 60, 1),
        "reviews": [{"pmid": p["pmid"], "section": p["screen"]["section"], "relevance": p["screen"]["relevance"],
                     "source": "pmc" if p["fulltext"] else "abstract", "mode": p["review"]["mode"],
                     "untraced_numbers": p["review"]["untraced"], "problems": p["review"]["problems"],
                     "related": [{"digest_date": r["digest_date"], "title": r["title"], "how": r["how"]} for r in p["related"]],
                     "attempts": p["review"]["attempts"]} for p in selected],
    }
    g.VERIFICATION.clear()
    g.VERIFICATION.update(report)
    g.save_digest(content)

    memory.setdefault("reviewed_titles", []).extend(p["title"] for p in selected)
    memory.setdefault("reviewed_dois", []).extend(p["doi"] for p in selected if p["doi"])
    memory.setdefault("articles", []).extend({
        "title": p["title"], "doi": f"https://doi.org/{p['doi']}" if p["doi"] else f"https://pubmed.ncbi.nlm.nih.gov/{p['pmid']}/",
        "journal": p["journal"], "date": p["date"], "topics": p["screen"].get("topics") or [],
        "key_finding": p["screen"].get("key_finding", ""), "study_type": p["screen"].get("study_type", "other"),
        "digest_date": g.file_date, "pmid": p["pmid"], "pmcid": p.get("pmcid") or "", "section": p["screen"]["section"],
        "keywords": p.get("keywords") or [], "mesh": p.get("mesh") or [], "anchor": dv.article_slug(p["title"]),
        "verified": "pubmed", "source": "local",
        "related": [mem.records[r["index"]].get("pmid") or mem.records[r["index"]].get("title") for r in p["related"]]}
        for p in selected)
    memory["last_run"] = g.today.isoformat()
    g.save_memory(memory)
    log(f"saved {len(selected)} reviews in {report['local_pipeline']['minutes']} min")

    if args.publish:
        git(repo, "add", "literature-monitor/")
        if git(repo, "diff", "--cached", "--quiet").returncode == 0:
            log("nothing changed; not committing")
            return 0
        c = git(repo, "-c", "user.name=Literature digest (local model)", "-c", "user.email=digest@sageproject.xyz",
                "commit", "-q", "-m", f"📚 Bi-weekly literature digest - {g.file_date} ({MODEL_LABEL})")
        if c.returncode != 0:
            log("commit failed: " + (c.stderr or c.stdout)[-300:])
            return 1
        pr = git(repo, "push", "-q")
        if pr.returncode != 0:
            log("push failed (is the GitHub token loaded?): " + (pr.stderr or pr.stdout)[-300:])
            return 1
        log("published and pushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
