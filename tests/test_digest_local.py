"""Offline tests for scripts/generate_digest_local.py (no network, no model server).

Run: python3 tests/test_digest_local.py      (or: python -m pytest tests/test_digest_local.py -q)
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import digest_verify as dv  # noqa: E402
import generate_digest_local as L  # noqa: E402

SOURCE = ("We enrolled 1,204 children; 37 (3.1%) had the outcome. The adjusted odds ratio was 0.42 "
          "(95% CI 0.21-0.84; P = .014). Median age was 46 months.")

PUBMED_XML = b"""<?xml version="1.0"?><PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>41234567</PMID>
<Article><Journal><JournalIssue><PubDate><Year>2027</Year><Month>Jan</Month></PubDate></JournalIssue>
<Title>The Pediatric infectious disease journal</Title><ISOAbbreviation>Pediatr Infect Dis J</ISOAbbreviation></Journal>
<ArticleTitle>Short-Course Therapy for <i>Kingella</i> Septic Arthritis in Young Children.</ArticleTitle>
<Abstract><AbstractText Label="BACKGROUND">Background text.</AbstractText><AbstractText Label="RESULTS">Results text.</AbstractText></Abstract>
<PublicationTypeList><PublicationType>Journal Article</PublicationType><PublicationType>Multicenter Study</PublicationType></PublicationTypeList>
<ArticleDate DateType="Electronic"><Year>2026</Year><Month>11</Month><Day>03</Day></ArticleDate></Article></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">41234567</ArticleId><ArticleId IdType="doi">10.1097/INF.0000000000009999</ArticleId>
<ArticleId IdType="pmc">PMC13000001</ArticleId></ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>"""


def test_numbers_skip_small_counts_and_years():
    assert L.numbers("In 2025, 3 of 1,204 (3.10%) had OR 0.42") == ["1204", "3.1", "0.42"]


def test_untraced_numbers():
    assert L.untraced_numbers("37 (3.1%) of 1,204; aOR 0.42 (0.21-0.84)", SOURCE) == []
    assert L.untraced_numbers("aOR 0.47 (0.21-0.84), NNT 33", SOURCE) == ["0.47", "33"]


def test_untraced_numbers_accepts_spelled_grouped_derived_and_ci():
    # every accepted case below was a false alarm in the 2026-12-07 dry run
    src = ("Thirty-two patients (7%) required ICU care. In 2024, more than 13 000 children; costs $122 957. "
           "Of 464, 37 at presentation and 24 progressed. Primed 234, naive 78.")
    rev = ("ICU 32 (7%); >13,000 children; $122,957; LRTI 61 (13%) = 37 + 24 of 464; N=312 (234 + 78); "
           "no 95% CI reported; invented 0.47 and 5,555")
    assert L.untraced_numbers(rev, src) == ["0.47", "5555"]


def test_repetition_ratio_flags_loops():
    assert L.repetition_ratio("the " * 200) > 0.9
    assert L.repetition_ratio(SOURCE * 1) == 0.0          # too short to judge
    assert L.repetition_ratio(" ".join(f"word{i}" for i in range(300))) == 0.0


def test_clean_review_strips_preamble_and_impact():
    text, impact = L.clean_review("Here is the review:\n- **Design:** x\n- **Limitations:** y\nIMPACT: practice-informing\n")
    assert impact == "practice-informing"
    assert text.startswith("- **Design:**") and "IMPACT" not in text


def test_review_problems():
    good = "\n".join(f"- **{lab}:** 37 of 1,204 children" for lab in ("Design", "Methods", "Key Findings", "Limitations"))
    assert L.review_problems(good, "stop", SOURCE) == []
    assert "hit max_tokens" in L.review_problems(good, "length", SOURCE)
    assert "missing sections" in L.review_problems("- **Design:** only", "stop", SOURCE)
    assert "repetition loop" in L.review_problems(good + " the" * 400, "stop", SOURCE)
    bad = good + " aOR 0.55, 0.66, 0.77 and 0.88"
    assert any(p.endswith("not in source") for p in L.review_problems(bad, "stop", SOURCE))


def _paper(i, section, rel, study="cohort", pmc=None):
    return {"pmid": str(i), "title": f"Paper {i}", "pmcid": pmc,
            "screen": {"section": section, "relevance": rel, "study_type": study, "practice_impact": "practice-informing"}}


def test_select_quotas_thresholds_and_case_reports():
    papers = [_paper(i, "peds_id", 4) for i in range(15)] + [_paper(100, "general_id", 3), _paper(101, "general_id", 4),
                                                             _paper(102, "peds_id", 4, "case-report"), _paper(103, "skip", 5)]
    chosen = L.select(papers)
    ids = {p["pmid"] for p in chosen}
    assert sum(1 for p in chosen if p["screen"]["section"] == "peds_id") == 9
    assert "100" not in ids and "101" in ids            # general_id needs relevance >= 4
    assert "102" not in ids and "103" not in ids        # case report below 5; skip never chosen
    assert len(L.select(papers, limit=3)) == 3


def test_select_prefers_full_text_on_ties():
    a, b = _paper(1, "pkpd", 4), _paper(2, "pkpd", 4, pmc="PMC1")
    assert L.select([a, b], limit=1)[0]["pmid"] == "2"


def test_is_digest_week_matches_workflow_parity():
    assert L.is_digest_week(datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc))
    assert not L.is_digest_week(datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc))
    assert L.is_digest_week(datetime(2026, 12, 13, 6, 30, tzinfo=timezone.utc))


def test_parse_pubmed():
    (p,) = L.parse_pubmed(PUBMED_XML)
    assert p["title"] == "Short-Course Therapy for Kingella Septic Arthritis in Young Children"
    assert p["journal"] == "Pediatric Infectious Disease Journal"
    assert p["date"] == "November 3, 2026"               # electronic date wins over the print issue
    assert p["doi"] == "10.1097/inf.0000000000009999" and p["pmcid"] == "PMC13000001"
    assert p["abstract"].startswith("BACKGROUND: Background text.")


def test_article_block_parses_in_digest_verify():
    (p,) = L.parse_pubmed(PUBMED_XML)
    p["fulltext"] = SOURCE
    p["review"] = {"text": "- **Design:** cohort\n- **Key Findings:** 37 (3.1%)", "problems": []}
    block = L.article_block(p)
    arts = dv.find_articles(block.splitlines())
    assert len(arts) == 1
    assert arts[0].doi_given == "10.1097/INF.0000000000009999".lower()
    assert arts[0].said == "open"
    p2 = dict(p, fulltext=None, review={"text": "- **Design:** x", "problems": ["2 numbers not in source"],
                                        "untraced": ["13000", "0.47", "13000"]})
    b2 = L.article_block(p2)
    assert "🔒" in b2 and "PAYWALL" in b2 and "> ⚠️ Number check: 13,000, 0.47 could not be matched" in b2
    assert dv.find_articles(b2.splitlines())[0].said == "paywalled"


def test_assemble_sections_and_practice_changing():
    p = _paper(7, "peds_id", 5)
    p.update(title="A practice-changing trial of something", journal="Pediatrics", date="December 1, 2026", doi="10.1/x",
             fulltext=None, review={"text": "- **Design:** RCT", "impact": "practice-changing", "problems": []})
    p["screen"].update(practice_impact="practice-changing", key_finding="It worked.")
    md = L.assemble([p], {"found": 10, "screened": 9, "fulltext": 0}, None)
    assert "brief was written" not in md
    assert md.count("\n## ") == 7                         # practice-changing + six sections (no brief)
    with_brief = L.assemble([p], {"found": 10, "screened": 9, "fulltext": 0}, "- **X**: y")
    assert "## 🔎" in with_brief and f"brief was written by {L.MODEL_LABEL} from" in with_brief
    assert "- **A practice-changing trial of something** (Pediatrics): It worked." in md
    assert md.count("No significant publications identified this period.") == 5


def test_local_brief_retries_and_rejects_invented_numbers(monkeypatch=None):
    digest = "**Paper A** 37 (3.1%) of 1,204 children. **Paper B** aOR 0.42."
    replies = iter([{"text": "- **Paper A**: 37 of 1,204 (3.1%)\n- **Paper B**: aOR 0.47\n- x", "finish": "stop", "seconds": 1},
                    {"text": "Here you go:\n- **Paper A**: 37 of 1,204 (3.1%)\n- **Paper B**: aOR 0.42\n- **C**: none",
                     "finish": "stop", "seconds": 1}])
    saved, logs = L.llm, []
    L.llm = lambda *a, **k: next(replies)
    try:
        out = L.local_brief(digest, log=logs.append)
    finally:
        L.llm = saved
    assert out.startswith("- **Paper A**") and "0.47" not in out
    assert any("0.47" in m for m in logs)                  # first attempt rejected for the invented number
    assert L.brief_problems("- one\n- two", digest) == ["2 bullets"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
