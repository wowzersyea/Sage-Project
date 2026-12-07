"""Offline tests for scripts/digest_memory.py and the related-review step (no network, no model server).

Run: python3 tests/test_digest_memory.py      (or: python -m pytest tests/test_digest_memory.py -q)
"""
import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import digest_memory as DM  # noqa: E402
import digest_verify as dv  # noqa: E402
import generate_digest as g  # noqa: E402
import generate_digest_local as L  # noqa: E402

LEVO = "Levofloxacin-Induced Ataxia in a Child After Complicated Pneumonia"
PCN = "Penicillin Allergy Delabeling in Children"
FAKE = "Universal VRE Screening in a High-Acuity PICU and Implications for Surveillance"


def _block(title, doi, finding):
    return (f"**🔓 {title}**\n*Pediatrics*, October 1, 2026 | [DOI](https://doi.org/{doi}) | [PubMed](https://pubmed.ncbi.nlm.nih.gov/1/)\n"
            f"**PDF:** Paywalled\n- **Access:** PAYWALLED\n- **Design:** case report\n- **Key Findings:** {finding}\n")


def _repo(tmp: Path) -> Path:
    d = tmp / "literature-monitor" / "digests"
    d.mkdir(parents=True)
    (d / "2026-10-04.json").write_text(json.dumps({"date": "2026-10-04", "content": "## 🦠 Pediatric ID Studies\n\n" + "\n".join([
        _block(LEVO, "10.1/levo", "A child developed ataxia on levofloxacin; it resolved after stopping the drug."),
        _block(FAKE, "10.1/fake", "VRE screening found colonisation in many patients.")])}))
    (d / "2026-11-15.json").write_text(json.dumps({"date": "2026-11-15", "content": "## 💊 Stewardship\n\n" +
                                                   _block(PCN, "10.1/pcn", "Most labelled children tolerated amoxicillin challenge.")}))
    recs = [
        {"title": LEVO, "doi": "https://doi.org/10.1/levo", "digest_date": "2026-10-04", "pmid": "111", "verified": "pubmed",
         "journal": "Pediatrics", "key_finding": "Fluoroquinolone neurotoxicity in a child.", "mesh": ["Levofloxacin", "Ataxia"]},
        {"title": FAKE, "doi": "", "digest_date": "2026-10-04", "verified": "unverified", "key_finding": "VRE levofloxacin"},
        {"title": PCN, "doi": "https://doi.org/10.1/pcn", "digest_date": "2026-11-15", "pmid": "222", "verified": "pubmed",
         "keywords": ["penicillin allergy", "delabeling", "amoxicillin challenge"]},
    ]
    (d / "reviewed_articles.json").write_text(json.dumps({"reviewed_dois": [], "reviewed_titles": [], "articles": recs}))
    return tmp


def test_search_ranks_by_keywords_and_skips_unverified_and_same_paper():
    with tempfile.TemporaryDirectory() as t:
        mem = DM.Memory.load(_repo(Path(t)))
        assert sum(1 for b in mem.blocks if b) == 3                     # every record found its digest text
        hits = mem.search(DM.query_words("levofloxacin liver injury"), k=5)
        assert hits[0]["title"] == LEVO and hits[0]["anchor"] == dv.article_slug(LEVO)
        assert FAKE in [h["title"] for h in hits]                       # plain search shows everything ...
        new = {"title": "Levofloxacin-Associated Drug-Induced Liver Injury in Hospitalized Children", "pmid": "999",
               "doi": "10.1/new", "keywords": ["levofloxacin", "hepatotoxicity"], "screen": {"topics": ["fluoroquinolone-safety"]}}
        cands = mem.candidates(new)
        assert [c["title"] for c in cands] == [LEVO]                    # ... candidates only verified records
        assert mem.candidates(dict(new, title=LEVO, pmid="111")) == []   # never the same paper
        pcn = mem.candidates({"title": "Beta-lactam allergy delabelling in adults", "keywords": ["penicillin allergy"]})
        assert pcn and pcn[0]["title"] == PCN                           # Porter stemming: delabelling ~ delabeling


def test_query_words_drop_stopwords_numbers_and_quotes():
    assert DM.query_words('Children "with" 2026 sepsis: a cohort study of IDS') == ["sepsis", "ids"]


def _fake_llm(reply):
    return lambda *a, **k: {"text": reply, "finish": "stop", "seconds": 0.1}


def test_find_related_validates_ids_numbers_and_limit():
    with tempfile.TemporaryDirectory() as t:
        mem = DM.Memory.load(_repo(Path(t)))
    p = {"pmid": "999", "title": "Levofloxacin liver injury in children", "doi": "10.1/new", "keywords": ["levofloxacin"],
         "screen": {"key_finding": "Liver injury on levofloxacin."}, "review": {"text": "- **Design:** cohort"}}
    saved = L.llm
    try:
        L.llm = _fake_llm('{"related": [{"id": 1, "how": "Same drug, a different adverse effect."}, {"id": 7, "how": "x"}]}')
        cands = mem.candidates(p)
        rel = L.find_related(p, cands, log=lambda *_: None)
        assert [r["title"] for r in rel] == [LEVO] and rel[0]["how"].startswith("Same drug")
        L.llm = _fake_llm('{"related": [{"id": 1, "how": "Liver injury in 12% versus ataxia."}]}')
        assert L.find_related(p, cands, log=lambda *_: None) == []        # a number in the sentence: dropped
        L.llm = _fake_llm("I cannot decide.")
        assert L.find_related(p, cands, log=lambda *_: None) == []
    finally:
        L.llm = saved


def test_related_line_keeps_the_article_parseable():
    (p,) = L.parse_pubmed(_PUBMED)
    p.update(fulltext=None, review={"text": "- **Design:** cohort", "problems": []},
             related=[{"title": "Old [bracketed] title", "digest_date": "2026-10-04", "anchor": "old-bracketed-title",
                       "how": "Same drug, a different adverse effect."}])
    block = L.article_block(p)
    assert ("- **Related past reviews:** [Old (bracketed) title](digests/2026-10-04.html#old-bracketed-title) "
            "(digest of October 4, 2026): Same drug, a different adverse effect.") in block
    (a,) = dv.find_articles(block.splitlines())
    assert a.doi_given == "10.1097/inf.0000000000009999"
    assert 'href="digests/2026-10-04.html#old-bracketed-title"' in g.markdown_to_html(block)


_PUBMED = b"""<?xml version="1.0"?><PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>41234567</PMID>
<Article><Journal><Title>Pediatrics</Title><ISOAbbreviation>Pediatrics</ISOAbbreviation></Journal>
<ArticleTitle>Levofloxacin-Associated Liver Injury in Children.</ArticleTitle>
<Abstract><AbstractText>Text.</AbstractText></Abstract>
<ArticleDate DateType="Electronic"><Year>2026</Year><Month>11</Month><Day>03</Day></ArticleDate></Article>
<MeshHeadingList><MeshHeading><DescriptorName UI="D064704">Levofloxacin</DescriptorName></MeshHeading>
<MeshHeading><DescriptorName UI="D056486">Chemical and Drug Induced Liver Injury</DescriptorName></MeshHeading></MeshHeadingList>
<KeywordList Owner="NOTNLM"><Keyword MajorTopicYN="N">fluoroquinolones</Keyword><Keyword MajorTopicYN="N">hepatotoxicity</Keyword></KeywordList>
</MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.1097/INF.0000000000009999</ArticleId></ArticleIdList>
</PubmedData></PubmedArticle></PubmedArticleSet>"""


def test_pubmed_keywords_and_mesh_are_parsed():
    (p,) = L.parse_pubmed(_PUBMED)
    assert p["keywords"] == ["fluoroquinolones", "hepatotoxicity"]
    assert p["mesh"] == ["Levofloxacin", "Chemical and Drug Induced Liver Injury"]
    art = next(ET.fromstring(_PUBMED).iter("PubmedArticle"))
    assert DM.pubmed_terms(art)["mesh"][0] == "Levofloxacin"


def test_already_reviewed_catches_pmid_and_reworded_titles():
    memory = {"articles": [{"title": "Penicillin Allergy Delabeling in Children.", "pmid": "222", "doi": ""}]}
    assert L.already_reviewed({"title": "Something else entirely here", "doi": None, "pmid": "222"}, memory, set(), set())
    assert L.already_reviewed({"title": "Penicillin allergy de-labeling in children", "doi": None, "pmid": "1"}, memory, set(), set())
    assert not L.already_reviewed({"title": "Cefazolin dosing in obese children", "doi": None, "pmid": "3"}, memory, set(), set())


def test_title_anchor_and_archive_page():
    html = g.markdown_to_html("**🔓 Clinical Outcomes & Factors of Parainfluenza Infection**\n### 🔒 Another Article Title For Test")
    assert f'id="{dv.article_slug("Clinical Outcomes & Factors of Parainfluenza Infection")}"' in html
    assert 'id="another-article-title-for-test"' in html
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as t:
        os.chdir(t)
        try:
            Path("literature-monitor/digests").mkdir(parents=True)
            g.write_digest_page({"date": "2026-10-04", "date_range": "x", "content": "**🔓 A Title That Is Long Enough Here**"},
                                "<html><head><title>t</title></head><body></body></html>")
            page = Path("literature-monitor/digests/2026-10-04.html").read_text()
            assert '<head>\n    <base href="../">' in page
            for _ in range(2):
                g.update_archive_manifest({"date": "2026-10-04", "date_range": "x"})
            assert len(json.loads(Path("literature-monitor/digests/manifest.json").read_text())["digests"]) == 1
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
        print("ok", fn.__name__)
    print(f"{len(tests)} passed")
