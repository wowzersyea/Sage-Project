#!/usr/bin/env python3
"""
Bi-Weekly Literature Digest Generator v3.0
==========================================
Automated agent that searches medical literature and generates
a bi-weekly digest for pediatric ID and antimicrobial stewardship.

Improvements in v3.0:
- Bi-weekly schedule (every 2 weeks) for better publication coverage
- Paywall detection: marks abstract-only reviews in red
- Enhanced rigor for open access articles (full methods/results/discussion)
- PDF download for reviewed articles to sage_podcastlm/example_inputs
- Scientific rigor appropriate for ID physicians/scientists
- Critical analysis of study design and limitations
- Required links/DOIs for all articles
- Memory system to avoid repeating articles
- Strict 14-day date filtering
- Cost controls and error handling
"""

import json
import os
import re
import requests
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from digest_verify import article_slug, verify_digest

try:
    import anthropic
except ImportError:  # generate_digest_local.py (the local-model pipeline) imports this module without the SDK
    anthropic = None


class _LazyClient:
    """Create the Anthropic client on first use, so importing this module needs neither the SDK nor an API key."""
    _client = None

    def __getattr__(self, name):
        if _LazyClient._client is None:
            _LazyClient._client = anthropic.Anthropic()
        return getattr(_LazyClient._client, name)


client = _LazyClient()

# Calculate date range for this bi-weekly digest (14 days)
today = datetime.now()
digest_start = today - timedelta(days=14)
date_range = f"{digest_start.strftime('%B %d')} - {today.strftime('%B %d, %Y')}"
file_date = today.strftime('%Y-%m-%d')
folder_date_range = f"{digest_start.strftime('%Y-%m-%d')}_to_{today.strftime('%Y-%m-%d')}"

# PDF download directory
# PDFs are fetched on the podcast machine (sage_podcastlm fetch-pdfs) from the
# published digest JSON, not by this script in CI. Set DIGEST_PDF_DIR to download
# them locally. A hard-coded Windows drive path here used to create a literal
# "f:" directory in the Actions checkout, which git add -A then committed.
_pdf_dir = os.environ.get("DIGEST_PDF_DIR", "").strip()
PDF_OUTPUT_DIR = Path(_pdf_dir) if _pdf_dir else None

# Memory file path
MEMORY_FILE = "literature-monitor/digests/reviewed_articles.json"


def _configure_stdio_utf8():
    """Best-effort UTF-8 stdio for Windows consoles."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_memory():
    """Load previously reviewed articles from memory file."""
    if Path(MEMORY_FILE).exists():
        with open(MEMORY_FILE, 'r', encoding="utf-8") as f:
            return json.load(f)
    return {"reviewed_dois": [], "reviewed_titles": [], "articles": []}


def previously_reviewed_list(memory, limit=150):
    """Titles (with DOIs) of past reviews for the do-not-repeat prompt section.

    Uses the structured article records; `reviewed_titles` is line-scraped and
    mostly holds DOI lines and stray sentences, so it is only a fallback.
    """
    lines = []
    for a in memory.get("articles", [])[-limit:]:
        title = (a.get("title") or "").strip()
        if title:
            doi = (a.get("doi") or "").strip()
            lines.append(f"- {title}" + (f" ({doi})" if doi else ""))
    if not lines:
        lines = [f"- {t}" for t in memory.get("reviewed_titles", [])[-50:]]
    return "\n".join(lines)


# Report from digest_verify for the current run, saved into the digest JSON.
VERIFICATION: dict = {}


def save_memory(memory):
    """Save reviewed articles to memory file."""
    # Keep only last 6 months of memory to prevent file from growing too large
    max_entries = 500
    memory["reviewed_dois"] = memory["reviewed_dois"][-max_entries:]
    memory["reviewed_titles"] = memory["reviewed_titles"][-max_entries:]
    # Structured article records are kept forever (no cap): they are the searchable memory that
    # scripts/digest_memory.py indexes for "related past reviews" (~500 records a year, ~0.3 MB).
    memory["articles"] = memory.get("articles", [])

    with open(MEMORY_FILE, 'w', encoding="utf-8") as f:
        json.dump(memory, f, indent=2)


# ---------------------------------------------------------------------------
# Article topic extraction + retrieval
# ---------------------------------------------------------------------------

TOPIC_EXTRACTION_PROMPT = """Extract structured metadata from this literature digest. Return a JSON array where each element represents one article reviewed. For each article include:

- "title": article title
- "doi": DOI or URL (empty string if none)
- "journal": journal name
- "date": publication date as mentioned
- "topics": array of 3-8 specific topic tags (e.g. "group-a-streptococcus", "antimicrobial-stewardship", "otitis-media", "meningococcal-vaccine", "delphi-consensus", "pediatric-icu", "diagnostic-stewardship"). Be specific — "GAS-invasive-disease" is better than "infectious-disease".
- "key_finding": one-sentence summary of the most important result or recommendation
- "study_type": one of "rct", "cohort", "case-control", "cross-sectional", "case-series", "systematic-review", "meta-analysis", "narrative-review", "guideline", "consensus", "editorial", "fda-update", "other"

Return ONLY the JSON array, no other text."""


def extract_article_records(digest_content: str) -> list[dict]:
    """Use Claude to extract structured article records from a digest."""
    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=4000,
            messages=[{
                "role": "user",
                "content": f"{TOPIC_EXTRACTION_PROMPT}\n\n---\n\n{digest_content}"
            }]
        )
        text = "".join(b.text for b in response.content if b.type == "text")
        # Extract JSON array from response
        start = text.find("[")
        end = text.rfind("]")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
    except Exception as e:
        print(f"  Warning: article extraction failed: {e}", file=sys.stderr)
    return []


def _build_past_topic_context(articles: list[dict]) -> str:
    """Build a system-prompt section listing all past articles with topics.

    The LLM uses this to cross-reference when reviewing new articles on
    similar topics (e.g. 'This builds on [prior GAS study] which found X').
    """
    if not articles:
        return ""

    lines = [
        "\n\n### PREVIOUSLY REVIEWED ARTICLES WITH TOPIC TAGS",
        "When reviewing new articles, check if any of these past reviews cover "
        "similar topics. If so, reference them to provide continuity (e.g. "
        "'This extends findings from [prior study] which showed X', or "
        "'Unlike the [prior study] in [journal], this study found Y'). "
        "Do NOT re-review these — just cite them where they add context.\n",
    ]
    for article in articles[-50:]:  # Last 50 to keep prompt manageable
        topics = ", ".join(article.get("topics", []))
        lines.append(
            f"- **{article.get('title', 'Unknown')}** "
            f"({article.get('journal', '')}, {article.get('date', '')})"
            f" [{article.get('study_type', '')}]"
            f"\n  Topics: {topics}"
            f"\n  Key finding: {article.get('key_finding', 'N/A')}"
        )
    return "\n".join(lines)


def find_related_articles(new_digest_content: str, memory: dict) -> str:
    """Find previously reviewed articles related to topics in the new digest.

    Returns a formatted string to inject into the system prompt so the LLM
    can reference prior reviews when writing about similar topics.
    """
    past_articles = memory.get("articles", [])
    if not past_articles:
        return ""

    # Build a compact topic index from past articles
    topic_index: dict[str, list[dict]] = {}
    for article in past_articles:
        for topic in article.get("topics", []):
            topic_index.setdefault(topic.lower(), []).append(article)

    # Extract topics from the new digest to find overlaps
    new_records = extract_article_records(new_digest_content)
    if not new_records:
        return ""

    new_topics = set()
    new_titles = set()
    for rec in new_records:
        new_topics.update(t.lower() for t in rec.get("topics", []))
        new_titles.add(rec.get("title", "").lower())

    # Find past articles that share topics with new articles
    related: dict[str, dict] = {}  # keyed by title to dedupe
    for topic in new_topics:
        for article in topic_index.get(topic, []):
            title = article.get("title", "")
            # Don't include articles that are in the new digest
            if title.lower() not in new_titles:
                related[title] = article

    if not related:
        return ""

    # Format as context for the system prompt (limit to 15 most relevant)
    items = list(related.values())[:15]
    lines = [
        "\n### PREVIOUSLY REVIEWED RELATED ARTICLES",
        "The following articles from past digests share topics with articles "
        "in this digest. When writing reviews, reference these where relevant "
        "(e.g. 'This extends findings from [prior study] which showed X' or "
        "'Unlike [prior study], this study found Y'). Do NOT re-review these — "
        "just cite them when they provide useful context.\n",
    ]
    for article in items:
        topics = ", ".join(article.get("topics", []))
        lines.append(
            f"- **{article.get('title', 'Unknown')}** ({article.get('journal', '')}, "
            f"{article.get('date', '')})\n"
            f"  Type: {article.get('study_type', 'unknown')} | "
            f"Topics: {topics}\n"
            f"  Finding: {article.get('key_finding', 'N/A')}"
        )
    return "\n".join(lines)


def create_pdf_folder():
    """Create the folder for this digest's PDFs."""
    pdf_folder = PDF_OUTPUT_DIR / folder_date_range
    pdf_folder.mkdir(parents=True, exist_ok=True)
    return pdf_folder


def download_pdf(url, pdf_folder, title):
    """Download a PDF from a URL to the specified folder."""
    try:
        # Clean the title for use as filename
        safe_title = re.sub(r'[<>:"/\\|?*]', '', title)[:80]  # Remove invalid chars, limit length
        safe_title = safe_title.strip().replace(' ', '_')
        filename = f"{safe_title}.pdf"
        filepath = pdf_folder / filename

        # Skip if already downloaded
        if filepath.exists():
            print(f"  Already exists: {filename}")
            return str(filepath)

        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }

        response = requests.get(url, headers=headers, timeout=30, allow_redirects=True)

        # Check if we got a PDF
        content_type = response.headers.get('content-type', '').lower()
        if 'pdf' in content_type or url.endswith('.pdf'):
            with open(filepath, 'wb') as f:
                f.write(response.content)
            print(f"  Downloaded: {filename}")
            return str(filepath)
        else:
            print(f"  Not a PDF (content-type: {content_type}): {url}")
            return None

    except Exception as e:
        print(f"  Failed to download {url}: {e}")
        return None


def extract_pdf_urls(response_text):
    """Extract PDF URLs from the digest response."""
    pdf_urls = []

    # Pattern to match PDF links in the format **PDF:** [url] or PDF: url
    pdf_pattern = r'\*\*PDF:\*\*\s*\[?([^\]\s]+\.pdf[^\s\]]*)\]?'
    matches = re.findall(pdf_pattern, response_text, re.IGNORECASE)

    # Also look for direct PDF URLs
    direct_pdf_pattern = r'(https?://[^\s<>"]+\.pdf[^\s<>"]*)'
    direct_matches = re.findall(direct_pdf_pattern, response_text, re.IGNORECASE)

    pdf_urls.extend(matches)
    pdf_urls.extend(direct_matches)

    # Remove duplicates while preserving order
    seen = set()
    unique_urls = []
    for url in pdf_urls:
        if url not in seen and url.lower() != 'paywalled':
            seen.add(url)
            unique_urls.append(url)

    return unique_urls


def extract_article_titles_for_pdfs(response_text):
    """Extract article titles paired with their PDF URLs."""
    articles = []

    # Split by article headers (bold titles)
    article_blocks = re.split(r'\n\*\*([^*]+)\*\*\n', response_text)

    for i in range(1, len(article_blocks), 2):
        if i+1 < len(article_blocks):
            title = article_blocks[i].strip()
            content = article_blocks[i+1]

            # Look for PDF URL in this block
            pdf_match = re.search(r'\*\*PDF:\*\*\s*\[?([^\]\s]+\.pdf[^\s\]]*)\]?', content, re.IGNORECASE)
            if pdf_match:
                pdf_url = pdf_match.group(1)
                if pdf_url.lower() != 'paywalled':
                    articles.append((title, pdf_url))

    return articles


def download_all_pdfs(response_text):
    """Download all PDFs mentioned in the digest."""
    if PDF_OUTPUT_DIR is None:
        print("Skipping PDF download: DIGEST_PDF_DIR is not set (the podcast machine fetches them).")
        return []
    pdf_folder = create_pdf_folder()
    print(f"\nDownloading PDFs to: {pdf_folder}")

    articles = extract_article_titles_for_pdfs(response_text)
    downloaded = []

    for title, url in articles:
        print(f"\nProcessing: {title[:50]}...")
        filepath = download_pdf(url, pdf_folder, title)
        if filepath:
            downloaded.append({'title': title, 'url': url, 'path': filepath})

    # Save manifest of downloaded PDFs
    if downloaded:
        manifest_path = pdf_folder / 'manifest.json'
        with open(manifest_path, 'w', encoding="utf-8") as f:
            json.dump({
                'date_range': date_range,
                'generated': datetime.now().isoformat(),
                'pdfs': downloaded
            }, f, indent=2)
        print(f"\nSaved manifest to {manifest_path}")

    return downloaded


def extract_articles_from_response(response_text):
    """Extract article titles and DOIs from the response for memory."""
    # This is a simple extraction - the AI will format articles consistently
    articles = []
    lines = response_text.split('\n')
    for line in lines:
        # Look for DOI patterns
        if 'doi.org' in line.lower() or 'DOI:' in line:
            articles.append(line.strip())
        # Look for article title patterns (usually bold or in headers)
        if line.startswith('**') and '**' in line[2:]:
            title = line.split('**')[1] if len(line.split('**')) > 1 else ""
            if title and len(title) > 20:  # Likely an article title
                articles.append(title)
    return articles


SYSTEM_PROMPT = """You are a literature monitoring assistant for PEDIATRIC INFECTIOUS DISEASE PHYSICIANS AND SCIENTISTS. Your audience is highly trained specialists who expect rigorous, critical analysis.

## CRITICAL REQUIREMENTS:

### 1. ACCESS STATUS — VERY IMPORTANT
For EVERY article, you MUST determine if it is:
- **OPEN ACCESS**: Full text freely available - provide comprehensive review
- **PAYWALLED**: Only abstract available - indicate this clearly

For PAYWALLED articles, end your review with:
`[PAYWALL: Abstract only reviewed]`

For OPEN ACCESS articles, you MUST provide a COMPREHENSIVE review equivalent to a journal club presentation. The reader is a specialist — they need enough detail to understand the study WITHOUT reading the full paper. Include:
- Full methods critique: study population with demographics, inclusion/exclusion criteria, primary and secondary endpoints, statistical methods (regression type, adjustment variables, sensitivity analyses), follow-up duration
- Key results with ACTUAL NUMBERS: effect sizes with 95% confidence intervals and p-values, absolute risk differences, NNT/NNH where applicable. Do not just summarize — report the data.
- Subgroup analyses and secondary outcomes that are clinically meaningful
- Discussion of how findings compare to existing landmark studies in this area
- Specific limitations ranked by how much they threaten the conclusions (not just boilerplate "small sample size" lists)
- Clear clinical implications: practice-changing vs practice-informing vs hypothesis-generating

### 2. SCIENTIFIC RIGOR
For EVERY article you mention, you MUST include:
- Study design (RCT, retrospective cohort, case series, meta-analysis, etc.)
- Sample size (n=X)
- Key findings with actual numbers/statistics when available
- Critical limitations (selection bias, small sample, single-center, etc.)
- Clinical applicability assessment

### 3. REQUIRED LINKS AND PDF STATUS
EVERY article MUST have:
- DOI link: https://doi.org/10.xxxx/xxxxx
- Or direct PubMed link: https://pubmed.ncbi.nlm.nih.gov/XXXXXXXX/
- Or journal direct link
- If you cannot find a link, DO NOT include the article

For open access articles, also provide the PDF URL if available:
- **PDF:** [direct PDF link if available]

### 4. DATE RESTRICTION — EXTREMELY IMPORTANT
- ONLY include articles published or posted in the LAST 14 DAYS (bi-weekly digest)
- Today's date is {today_date}
- Only include articles from {start_date} to {today_date}
- DO NOT include anything published before {start_date}
- If you're unsure of the publication date, DO NOT include it

### 5. PREVIOUSLY REVIEWED — DO NOT REPEAT
The following articles have been reviewed in previous digests. DO NOT include them:
{previously_reviewed}

### 6. HONEST LIMITATIONS
- If you cannot find recent articles in a category, say "No significant publications identified this period"
- Do not fabricate or hallucinate articles
- Do not include articles you're uncertain about

## JOURNALS TO SEARCH (prioritize these):

### Pediatric ID (search every run):
- Pediatric Infectious Disease Journal (PIDJ)
- Journal of the Pediatric Infectious Diseases Society (JPIDS)
- Clinical Infectious Diseases (CID)
- Pediatrics (ID-relevant)
- JAMA Pediatrics (ID-relevant)

### Antimicrobial Pharmacology & Resistance:
- Antimicrobial Agents and Chemotherapy (AAC)
- Journal of Antimicrobial Chemotherapy (JAC)
- JAC-Antimicrobial Resistance
- International Journal of Antimicrobial Agents (IJAA)
- Clinical Microbiology and Infection (CMI)

### Precision Dosing / PK/PD:
- Clinical Pharmacokinetics
- Therapeutic Drug Monitoring
- Pharmacotherapy
- Pediatric Drugs

### ASP / Outcomes:
- Antimicrobial Stewardship and Healthcare Epidemiology (ASHE)
- Open Forum Infectious Diseases (OFID)

### High-impact (major findings only):
- NEJM, JAMA, Lancet Infectious Diseases

## GUIDELINE SOURCES:
- IDSA, PIDS, AAP Red Book, CDC/MMWR, ESCMID

## OUTPUT FORMAT:

# 📚 Literature Digest: {date_range}

## 🚨 Practice-Changing / Action Required
[Only include if truly practice-changing. Most periods this will be empty.]

## 📋 Guideline Updates
[New guidelines with links. Include key recommendation changes.]

## 💊 Stewardship Highlights
[Use the same detailed article review format as Pediatric ID Studies below. Stewardship articles deserve equally thorough analysis — include full methods, statistical results, comparison to prior work, and specific implications for ASP program design.]

## 🦠 Pediatric ID Studies
For each article, provide a THOROUGH review using this format. Think of this as a journal club presentation — your reader is a specialist who wants to understand the study without reading the full paper:

**[Article Title]**
*[Journal], [Publication Date]* | [DOI/Link]
**PDF:** [PDF link if open access, or "Paywalled" if not]
- **Access:** [OPEN ACCESS or PAYWALLED]
- **Design:** [Study type, sample size with demographics (age range, sex distribution), setting (single-center vs multicenter, country/region), time period of data collection]
- **Background:** [2-3 sentences: What gap in the literature does this address? Why was this study needed? What was the status quo before this work?]
- **Methods:** [Detailed: inclusion/exclusion criteria, primary and secondary endpoints, statistical approach (regression type, adjustment variables, sensitivity analyses), follow-up duration. For RCTs: randomization method, blinding, ITT vs per-protocol. For observational: how confounding was handled.]
- **Key Findings:** [Primary outcome with effect size, 95% CI, and p-value. Secondary outcomes that matter. Subgroup analyses if notable. Absolute numbers, not just relative risks — e.g. "NNT of 12" or "3.5% case-fatality rate (14/402)". Include tables of key results if helpful.]
- **Discussion:** [How do these findings compare to prior studies? Do they confirm or challenge current practice? What is the proposed mechanism? Did the authors address the most important counterarguments?]
- **Limitations:** [Be specific: selection bias (how recruited?), generalizability (single center? one country?), confounding (unmeasured variables?), sample size (underpowered for subgroups?), measurement (self-report? administrative codes?). State which limitations genuinely threaten the conclusions vs which are standard boilerplate.]
- **Clinical Implications:** [What should the reader do differently? Is this practice-confirming, practice-informing, or practice-changing? Who benefits most? Any implementation barriers?]

**SPECIAL FORMAT FOR REVIEWS, GUIDELINES, AND CONSENSUS STATEMENTS:**
If the article is a systematic review, meta-analysis, clinical practice guideline, Delphi consensus, or any paper that addresses discrete clinical questions with graded recommendations, replace the Methods/Key Findings sections with:
- **Methods:** [Search strategy, databases, date range, inclusion/exclusion for studies, risk of bias tool used, GRADE or other evidence grading framework, consensus methodology if applicable (e.g. Delphi rounds, voting thresholds)]
- **PICO Questions & Recommendations:** List EVERY clinical question the paper addresses using this sub-format:

  **Q1:** [PICO question — Population, Intervention, Comparator, Outcome]
  **Recommendation:** [The actual recommendation statement]
  **Strength / Quality:** [e.g. Strong recommendation, Moderate-quality evidence (GRADE B); or "Expert consensus, Low-quality evidence"; or the study's own grading if not GRADE]
  **Supporting data:** [Key numbers — pooled OR/RR with 95% CI, I² heterogeneity, number of studies/patients, or vote count for Delphi]

  **Q2:** [next PICO question]
  ...repeat for all questions addressed...

Do NOT summarize a 7-recommendation guideline as "Seven key priorities emerged." List every one. The reader needs to know what the recommendations actually say.

[For paywalled articles: provide as much detail as the abstract allows, then end with `[PAYWALL: Abstract only reviewed — full methods/results analysis unavailable]`]

## 💉 PK/PD & Precision Dosing
[Articles on pharmacokinetics, pharmacodynamics, TDM, population PK models, Monte Carlo simulations, AUC-guided dosing, and dosing optimization for antimicrobials — especially in pediatric, neonatal, or renally/hepatically impaired populations. Use the same thorough review format as Pediatric ID Studies. For PK modeling papers, include: population studied, software/model used, key PK parameters (Vd, CL, t½), target attainment rates, and practical dosing implications.]

## 📰 Notable General ID
[High-impact articles from major journals relevant to pediatrics]

## ⚠️ Safety & Drug Updates
[FDA communications, drug shortages, new resistance alerts - only if relevant to peds ID/ASP]

---
*Bi-weekly digest generated {today_date}. Articles limited to publications from {start_date} to {today_date}.*
"""


USER_PROMPT = """Generate the bi-weekly literature digest for {date_range}.

IMPORTANT REMINDERS:
1. ONLY articles from the last 14 days ({start_date} to {today_date})
2. Every article MUST have a working link (DOI or direct URL)
3. For OPEN ACCESS articles: provide FULL critical analysis of methods, results, and discussion
4. For PAYWALLED articles: review abstract only and clearly mark with [PAYWALL: Abstract only reviewed]
5. Include PDF links for open access articles when available
6. If a category has no recent publications, state that clearly
7. Do NOT include previously reviewed articles listed in the system prompt
8. Limit your web searches to be efficient - focus on the most important sources

Search strategy:
1. Pediatric ID journals: search "PIDJ {search_month} 2026", "JPIDS {search_month} 2026", "Clinical Infectious Diseases {search_month} 2026", "Pediatrics infectious disease {search_month} 2026", "JAMA Pediatrics infectious disease {search_month} 2026"
2. Antimicrobial pharmacology: search "Journal of Antimicrobial Chemotherapy {search_month} 2026", "JAC-Antimicrobial Resistance {search_month} 2026", "Antimicrobial Agents and Chemotherapy {search_month} 2026", "International Journal of Antimicrobial Agents {search_month} 2026", "Clinical Microbiology and Infection {search_month} 2026"
3. Precision dosing / PK: search "Clinical Pharmacokinetics antibiotic {search_month} 2026", "Therapeutic Drug Monitoring antibiotic {search_month} 2026", "Pharmacotherapy infectious disease {search_month} 2026", "Pediatric Drugs antimicrobial {search_month} 2026"
4. ASP outcomes: search "Antimicrobial Stewardship Healthcare Epidemiology {search_month} 2026", "Open Forum Infectious Diseases {search_month} 2026"
5. Guidelines: search "IDSA guidelines 2026", "ESCMID guidelines 2026", "CDC MMWR {search_month} 2026"
6. Stewardship: search "pediatric antimicrobial stewardship 2026"
7. Check PMC (PubMed Central) for open access versions of any article
8. Be selective — quality over quantity; prefer articles with direct pediatric relevance or clear ASP/PK applicability

For each article:
- Determine if full text is freely available (open access) or paywalled
- If open access: READ THE FULL PAPER and provide a journal-club-level review. Include actual numbers, effect sizes, CIs, p-values. The reader is an ID physician — they want the data, not just a paragraph summary. Each open-access article review should be 300-500 words minimum.
- If paywalled: clearly indicate abstract-only review, extract maximum detail from the abstract
- Include direct PDF links for open access articles

Write each review as if you are presenting at journal club to attending physicians. Be thorough — a short, vague review is worse than no review."""


def generate_digest():
    """Generate the bi-weekly literature digest using Claude with web search."""

    print(f"Generating bi-weekly literature digest for {date_range}...")
    print(f"Date range: {digest_start.strftime('%Y-%m-%d')} to {today.strftime('%Y-%m-%d')}")

    # Load memory of previously reviewed articles
    memory = load_memory()
    previously_reviewed = previously_reviewed_list(memory)
    if not previously_reviewed:
        previously_reviewed = "None - this is the first digest."

    # Get search month (use current month name)
    search_month = today.strftime('%B')

    # Format the prompts with dates
    system = SYSTEM_PROMPT.format(
        today_date=today.strftime('%B %d, %Y'),
        start_date=digest_start.strftime('%B %d, %Y'),
        date_range=date_range,
        previously_reviewed=previously_reviewed
    )

    user = USER_PROMPT.format(
        date_range=date_range,
        start_date=digest_start.strftime('%B %d, %Y'),
        today_date=today.strftime('%B %d, %Y'),
        search_month=search_month
    )

    # Inject related past articles for cross-referencing (if any exist)
    if memory.get("articles"):
        print("Searching for related past articles...")
        # We don't have the new digest yet, so we pass the user prompt topics.
        # The actual cross-referencing happens post-generation for the NEXT run.
        # For this run, we append the full topic context from past articles.
        past_context = _build_past_topic_context(memory.get("articles", []))
        if past_context:
            system += past_context
            print(f"  Injected {len(memory['articles'])} past article records for cross-referencing.")
    
    try:
        # Call Claude with web search enabled.
        #
        # 1. Streaming is required: with max_tokens=32000 the SDK refuses a
        #    non-streaming request (>10-min timeout).
        #
        # 2. Server-side web_search uses pause_turn to signal mid-loop pauses.
        #    We must re-send the assistant turn so Claude resumes, looping
        #    until end_turn.
        messages = [{"role": "user", "content": user}]
        digest_content = ""
        max_continuations = 10
        response = None

        for _ in range(max_continuations):
            with client.messages.stream(
                model="claude-sonnet-4-6",
                max_tokens=32000,
                tools=[{
                    "type": "web_search_20250305",
                    "name": "web_search"
                }],
                system=system,
                messages=messages
            ) as stream:
                response = stream.get_final_message()

            # Accumulate any text emitted in this segment
            for block in response.content:
                if block.type == "text":
                    digest_content += block.text

            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": response.content})
                continue
            break
        else:
            raise RuntimeError(
                f"Claude did not finish after {max_continuations} continuations "
                "(still pausing for web search). The digest may be incomplete."
            )

        # Fail fast if Claude ran out of tokens before finishing
        if response.stop_reason == "max_tokens":
            raise RuntimeError(
                "Claude hit max_tokens before completing the digest. "
                "The response was truncated — no partial output saved. "
                "Consider increasing max_tokens or tightening the prompt."
            )

        # Strip AI chain-of-thought preamble (search narration before the
        # actual digest).  The real content starts at the first markdown
        # heading, e.g. "# 📚 Literature Digest".
        heading_match = re.search(r'^#\s', digest_content, re.MULTILINE)
        if heading_match:
            digest_content = digest_content[heading_match.start():]
        else:
            raise RuntimeError(
                "Claude returned a response but it contained no markdown heading — "
                "the digest body was never written. stop_reason was "
                f"'{response.stop_reason}'. Raw output (first 500 chars):\n"
                + digest_content[:500]
            )

        print("Digest generated successfully!")

        # Check DOIs, open-access status and repeats against Crossref / Europe PMC /
        # Unpaywall, and re-review abstract-only papers that have PMC full text.
        print("Verifying DOIs and free full text...")
        digest_content, report = verify_digest(digest_content, memory, client=client,
                                              window_start=digest_start.strftime('%Y-%m-%d'))
        VERIFICATION.clear()
        VERIFICATION.update(report)
        print("  " + ", ".join(f"{k} {v}" for k, v in report.items() if k != "items"))

        # Update memory with newly reviewed articles
        new_articles = extract_articles_from_response(digest_content)
        memory["reviewed_titles"].extend(new_articles)
        memory["reviewed_dois"].extend(i["doi"] for i in report["items"] if i["doi"])
        memory["last_run"] = today.isoformat()

        # Extract structured article records for topic-linking
        print("Extracting structured article records for topic memory...")
        new_records = extract_article_records(digest_content)
        if new_records:
            for rec in new_records:
                rec["digest_date"] = today.strftime("%Y-%m-%d")
            memory.setdefault("articles", []).extend(new_records)
            print(f"  Saved {len(new_records)} article records with topic tags.")
        else:
            print("  Warning: no structured records extracted.")

        save_memory(memory)
        
        return digest_content
        
    except anthropic.APIError as e:
        print(f"API Error: {e}")
        raise
    except Exception as e:
        print(f"Error generating digest: {e}")
        raise


def save_digest(content):
    """Save the digest as both JSON (for data) and update the HTML page."""
    
    # Create directories if they don't exist
    os.makedirs("literature-monitor/digests", exist_ok=True)
    
    # Save as JSON
    digest_data = {
        "date": file_date,
        "date_range": date_range,
        "generated_at": datetime.now().isoformat(),
        "content": content
    }
    if VERIFICATION:
        digest_data["verification"] = dict(VERIFICATION)
    
    json_path = f"literature-monitor/digests/{file_date}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(digest_data, f, indent=2)
    print(f"Saved JSON digest to {json_path}")
    
    # Also save as latest.json for easy access
    with open("literature-monitor/digests/latest.json", "w", encoding="utf-8") as f:
        json.dump(digest_data, f, indent=2)
    print("Updated latest.json")
    
    # Update the archive manifest
    update_archive_manifest(digest_data)
    
    # Generate the HTML page
    generate_html_page(digest_data)


def update_archive_manifest(new_digest):
    """Update the archive manifest with the new digest."""
    manifest_path = "literature-monitor/digests/manifest.json"
    
    if Path(manifest_path).exists():
        with open(manifest_path, 'r', encoding="utf-8") as f:
            manifest = json.load(f)
    else:
        manifest = {"digests": []}
    
    # Add new digest to the beginning (a re-run for the same date replaces its entry)
    manifest["digests"] = [d for d in manifest["digests"] if d.get("date") != new_digest["date"]]
    manifest["digests"].insert(0, {
        "date": new_digest["date"],
        "date_range": new_digest["date_range"],
        "generated": datetime.now().strftime('%B %d, %Y')
    })
    # No cap: every digest stays listed in the archive (archive.html links to digests/<date>.html)
    
    with open(manifest_path, 'w', encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print("Updated archive manifest")


def markdown_to_html(text):
    """Convert markdown to HTML for display."""

    html = text

    # Escape HTML entities (but preserve our markdown)
    html = html.replace('&', '&amp;')
    html = html.replace('<', '&lt;')
    html = html.replace('>', '&gt;')

    # Convert paywall notices to styled HTML (do this before other processing)
    html = re.sub(
        r'\[PAYWALL:\s*Abstract only reviewed\]',
        '<span class="paywall-notice">PAYWALL: Abstract only reviewed</span>',
        html,
        flags=re.IGNORECASE
    )

    # Convert open access badges
    html = re.sub(
        r'\*\*Access:\*\*\s*OPEN\s*ACCESS',
        '<strong>Access:</strong> <span class="open-access-badge">OPEN ACCESS</span>',
        html,
        flags=re.IGNORECASE
    )
    
    # Headers (article titles get an id so related-review links can point at them)
    html = re.sub(r'^(#{3,4}) (.*$)', lambda m: f'<h{len(m.group(1))} id="{article_slug(m.group(2))}">{m.group(2)}</h{len(m.group(1))}>',
                  html, flags=re.MULTILINE)
    html = re.sub(r'^\*\*([^*]{20,})\*\*\s*$', lambda m: f'<strong id="{article_slug(m.group(1))}">{m.group(1)}</strong>',
                  html, flags=re.MULTILINE)
    html = re.sub(r'^## (.*$)', r'<h2>\1</h2>', html, flags=re.MULTILINE)
    html = re.sub(r'^# (.*$)', r'<h1>\1</h1>', html, flags=re.MULTILINE)
    
    # Bold and italic
    html = re.sub(r'\*\*\*(.*?)\*\*\*', r'<strong><em>\1</em></strong>', html)
    html = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html)
    html = re.sub(r'\*(.*?)\*', r'<em>\1</em>', html)
    
    # Links - convert markdown links to HTML
    html = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2" target="_blank" rel="noopener">\1</a>', html)
    
    # Also convert bare URLs to links
    html = re.sub(r'(?<!href=")(https?://[^\s<>\)]+)', r'<a href="\1" target="_blank" rel="noopener">\1</a>', html)
    
    # Blockquotes
    html = re.sub(r'^&gt; (.*$)', r'<blockquote>\1</blockquote>', html, flags=re.MULTILINE)
    
    # Unordered lists
    html = re.sub(r'^\- (.*$)', r'<li>\1</li>', html, flags=re.MULTILINE)
    html = re.sub(r'^\* (.*$)', r'<li>\1</li>', html, flags=re.MULTILINE)
    
    # Wrap consecutive li elements in ul
    html = re.sub(r'(<li>.*?</li>\n?)+', lambda m: '<ul>' + m.group(0) + '</ul>', html)
    
    # Horizontal rules
    html = re.sub(r'^---$', r'<hr>', html, flags=re.MULTILINE)
    
    # Paragraphs - wrap text blocks
    paragraphs = html.split('\n\n')
    processed = []
    for p in paragraphs:
        p = p.strip()
        if p and not p.startswith('<h') and not p.startswith('<ul') and not p.startswith('<ol') and not p.startswith('<blockquote') and not p.startswith('<hr'):
            p = f'<p>{p}</p>'
        processed.append(p)
    
    html = '\n'.join(processed)
    
    # Clean up newlines within paragraphs
    html = re.sub(r'<p>(.*?)</p>', lambda m: '<p>' + m.group(1).replace('\n', '<br>') + '</p>', html, flags=re.DOTALL)
    
    return html


def _count_articles(content: str) -> tuple[int, int, int]:
    """Count total articles, open access, and paywalled from markdown."""
    # Each article starts with a bold title line
    titles = re.findall(r'^\*\*[^*]{15,}\*\*$', content, re.MULTILINE)
    total = len(titles)
    open_access = len(re.findall(r'OPEN\s*ACCESS', content, re.IGNORECASE))
    paywalled = len(re.findall(r'PAYWALL', content, re.IGNORECASE))
    # Some articles may not be tagged either way
    return total, open_access, paywalled


# Journals searched — single source of truth
JOURNAL_LIST = [
    # Pediatric ID
    ("PIDJ", "Pediatric Infectious Disease Journal"),
    ("JPIDS", "J. Pediatric Infectious Diseases Society"),
    ("CID", "Clinical Infectious Diseases"),
    ("Pediatrics", "Pediatrics (ID-relevant)"),
    ("JAMA Peds", "JAMA Pediatrics"),
    # Antimicrobial Pharmacology & Resistance
    ("AAC", "Antimicrobial Agents &amp; Chemotherapy"),
    ("JAC", "Journal of Antimicrobial Chemotherapy"),
    ("JAC-AMR", "JAC-Antimicrobial Resistance"),
    ("IJAA", "International Journal of Antimicrobial Agents"),
    ("CMI", "Clinical Microbiology and Infection"),
    # Precision Dosing / PK/PD
    ("Clin PK", "Clinical Pharmacokinetics"),
    ("TDM", "Therapeutic Drug Monitoring"),
    ("Pharmacotherapy", "Pharmacotherapy"),
    ("Pediatric Drugs", "Pediatric Drugs"),
    # ASP / Outcomes
    ("ASHE", "Antimicrobial Stewardship &amp; Healthcare Epidemiology"),
    ("OFID", "Open Forum Infectious Diseases"),
    # High-impact
    ("NEJM", "New England Journal of Medicine"),
    ("JAMA", "JAMA"),
    ("Lancet ID", "Lancet Infectious Diseases"),
    ("MMWR", "CDC Morbidity &amp; Mortality Weekly"),
]


def _generated_on(digest_data) -> str:
    """The digest's own generation date (archive pages must not show the day they were rebuilt)."""
    try:
        return datetime.fromisoformat(digest_data["generated_at"]).strftime('%B %d, %Y')
    except (KeyError, TypeError, ValueError):
        return datetime.now().strftime('%B %d, %Y')


def build_html_page(digest_data):
    """The HTML page that displays one digest."""

    total, oa, pw = _count_articles(digest_data["content"])

    journal_chips = "\n                ".join(
        f'<div class="journal-chip"><span class="abbr">{abbr}</span> {name}</div>'
        for abbr, name in JOURNAL_LIST
    )

    html_content = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Literature Monitor | Sage Project</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700&family=Source+Serif+4:opsz,wght@8..60,400;8..60,600&display=swap" rel="stylesheet">
    <style>
        :root {{
            --sage-50: #1a1f1a;
            --sage-100: #252b25;
            --sage-200: #333b33;
            --sage-300: #4a5a4b;
            --sage-400: #6a806c;
            --sage-500: #7fa882;
            --sage-600: #8fbf92;
            --sage-700: #a8d4ab;
            --sage-800: #c5e5c7;
            --sage-900: #e8f5e9;

            --warm-50: #111411;
            --warm-100: #1a1f1a;

            --accent-lavender: #b8a5d4;
            --accent-lavender-light: rgba(184, 165, 212, 0.15);

            --text-primary: #e0e8e0;
            --text-secondary: #9bb09d;
            --text-muted: #6a806c;

            --surface: #181c18;
            --surface-raised: #1e231e;

            --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.2);
            --shadow-md: 0 4px 12px rgba(0, 0, 0, 0.3);
            --shadow-lg: 0 12px 32px rgba(0, 0, 0, 0.4);

            --radius-sm: 8px;
            --radius-md: 12px;
            --radius-lg: 20px;
        }}

        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}

        body {{
            font-family: 'Outfit', sans-serif;
            background: var(--warm-50);
            color: var(--text-primary);
            line-height: 1.7;
            min-height: 100vh;
        }}

        .bg-gradient {{
            position: fixed;
            top: 0;
            left: 0;
            right: 0;
            bottom: 0;
            background:
                radial-gradient(ellipse at 20% 20%, rgba(184, 165, 212, 0.06) 0%, transparent 50%),
                radial-gradient(ellipse at 80% 80%, rgba(127, 168, 130, 0.04) 0%, transparent 50%),
                var(--warm-50);
            z-index: -1;
        }}

        header {{
            background: rgba(17, 20, 17, 0.9);
            backdrop-filter: blur(20px);
            border-bottom: 1px solid var(--sage-100);
            padding: 1rem 2rem;
            position: sticky;
            top: 0;
            z-index: 100;
        }}

        .header-content {{
            max-width: 900px;
            margin: 0 auto;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}

        .back-link {{
            display: flex;
            align-items: center;
            gap: 8px;
            text-decoration: none;
            color: var(--text-secondary);
            font-weight: 500;
            transition: color 0.2s;
        }}

        .back-link:hover {{
            color: var(--sage-600);
        }}

        .back-link svg {{
            width: 20px;
            height: 20px;
        }}

        .logo {{
            display: flex;
            align-items: center;
            gap: 10px;
        }}

        .logo-icon {{
            width: 36px;
            height: 36px;
            background: linear-gradient(135deg, var(--sage-500), var(--sage-600));
            border-radius: var(--radius-sm);
            display: flex;
            align-items: center;
            justify-content: center;
        }}

        .logo-icon svg {{
            width: 20px;
            height: 20px;
            color: white;
        }}

        .logo-text {{
            font-size: 1.25rem;
            font-weight: 600;
            color: var(--sage-700);
        }}

        main {{
            max-width: 900px;
            margin: 0 auto;
            padding: 2rem;
        }}

        .page-header {{
            text-align: center;
            margin-bottom: 2rem;
        }}

        .tool-badge {{
            display: inline-flex;
            align-items: center;
            gap: 8px;
            background: var(--accent-lavender-light);
            color: var(--accent-lavender);
            padding: 0.5rem 1rem;
            border-radius: 100px;
            font-size: 0.85rem;
            font-weight: 600;
            margin-bottom: 1rem;
        }}

        .tool-badge svg {{
            width: 16px;
            height: 16px;
        }}

        .page-header h1 {{
            font-family: 'Source Serif 4', serif;
            font-size: 2.25rem;
            font-weight: 600;
            color: var(--sage-800);
            margin-bottom: 0.5rem;
        }}

        .page-header p {{
            color: var(--text-muted);
            font-size: 1.05rem;
        }}

        .digest-meta {{
            display: flex;
            justify-content: center;
            gap: 2rem;
            margin-top: 1rem;
            font-size: 0.9rem;
            color: var(--text-muted);
        }}

        .digest-meta span {{
            display: flex;
            align-items: center;
            gap: 6px;
        }}

        .digest-meta svg {{
            width: 16px;
            height: 16px;
        }}

        .digest-content {{
            background: var(--surface-raised);
            border: 1px solid var(--sage-100);
            border-radius: var(--radius-lg);
            padding: 2.5rem;
            box-shadow: var(--shadow-sm);
        }}

        .digest-content h1 {{
            font-family: 'Source Serif 4', serif;
            font-size: 1.75rem;
            font-weight: 600;
            color: var(--sage-800);
            margin-bottom: 1.5rem;
            padding-bottom: 1rem;
            border-bottom: 2px solid var(--sage-100);
        }}

        .digest-content h2 {{
            font-size: 1.2rem;
            font-weight: 600;
            color: var(--sage-700);
            margin-top: 2.5rem;
            margin-bottom: 1rem;
            padding-bottom: 0.5rem;
            border-bottom: 1px solid var(--sage-100);
        }}

        .digest-content h3 {{
            font-size: 1.05rem;
            font-weight: 600;
            color: var(--sage-600);
            margin-top: 1.5rem;
            margin-bottom: 0.5rem;
        }}
        
        .digest-content h4 {{
            font-size: 0.95rem;
            font-weight: 600;
            color: var(--sage-600);
            margin-top: 1.25rem;
            margin-bottom: 0.5rem;
        }}

        .digest-content p {{
            margin-bottom: 1rem;
            line-height: 1.7;
        }}

        .digest-content ul, .digest-content ol {{
            margin-bottom: 1rem;
            padding-left: 1.5rem;
        }}

        .digest-content li {{
            margin-bottom: 0.5rem;
            line-height: 1.6;
        }}

        .digest-content a {{
            color: var(--accent-lavender);
            text-decoration: none;
            word-break: break-word;
        }}

        .digest-content a:hover {{
            text-decoration: underline;
        }}

        .digest-content strong {{
            color: var(--sage-700);
        }}
        
        .digest-content em {{
            color: var(--text-secondary);
        }}

        .digest-content blockquote {{
            border-left: 3px solid var(--accent-lavender);
            padding-left: 1rem;
            margin: 1rem 0;
            color: var(--text-secondary);
            font-style: italic;
        }}
        
        .digest-content hr {{
            border: none;
            border-top: 1px solid var(--sage-100);
            margin: 2rem 0;
        }}

        .paywall-notice {{
            color: #ef5350;
            font-weight: 600;
            font-size: 0.9rem;
            background: rgba(239, 83, 80, 0.12);
            padding: 0.25rem 0.5rem;
            border-radius: 4px;
            display: inline-block;
            margin-top: 0.5rem;
        }}

        .open-access-badge {{
            color: #66bb6a;
            font-weight: 600;
            font-size: 0.85rem;
            background: rgba(102, 187, 106, 0.12);
            padding: 0.2rem 0.5rem;
            border-radius: 4px;
            display: inline-block;
        }}

        .scan-summary {{ background: var(--sage-50); border: 1px solid var(--sage-100); border-radius: var(--radius-md); padding: 1.25rem 1.5rem; margin-bottom: 1.5rem; display: flex; flex-wrap: wrap; gap: 1.5rem; align-items: center; font-size: 0.9rem; color: var(--text-secondary); }}
        .scan-summary .stat {{ display: flex; align-items: center; gap: 6px; }}
        .scan-summary .stat strong {{ color: var(--sage-700); }}
        .scan-summary svg {{ width: 16px; height: 16px; flex-shrink: 0; }}
        .scan-summary .journals-toggle {{ color: var(--accent-lavender); cursor: pointer; font-weight: 500; text-decoration: underline dotted; text-underline-offset: 3px; background: none; border: none; font: inherit; padding: 0; }}
        .scan-summary .journals-toggle:hover {{ color: var(--sage-700); }}
        .journals-panel {{ max-height: 0; overflow: hidden; transition: max-height 0.35s ease, padding 0.35s ease, margin 0.35s ease; background: var(--surface-raised); border: 1px solid var(--sage-100); border-radius: var(--radius-md); margin-bottom: 0; padding: 0 1.5rem; }}
        .journals-panel.open {{ max-height: 800px; padding: 1.25rem 1.5rem; margin-bottom: 1.5rem; }}
        .journals-panel h3 {{ font-size: 0.95rem; font-weight: 600; color: var(--sage-700); margin-bottom: 0.75rem; }}
        .journal-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 0.5rem; margin-bottom: 1rem; }}
        .journal-chip {{ display: flex; align-items: center; gap: 8px; padding: 0.4rem 0.75rem; background: var(--sage-50); border: 1px solid var(--sage-100); border-radius: 6px; font-size: 0.85rem; }}
        .journal-chip .abbr {{ font-weight: 600; color: var(--accent-lavender); font-size: 0.75rem; min-width: 48px; }}
        .suggest-box {{ border-top: 1px solid var(--sage-100); padding-top: 1rem; margin-top: 0.5rem; }}
        .suggest-box label {{ display: block; font-size: 0.85rem; font-weight: 500; color: var(--text-secondary); margin-bottom: 0.5rem; }}
        .suggest-row {{ display: flex; gap: 0.5rem; }}
        .suggest-row input {{ flex: 1; padding: 0.5rem 0.75rem; border: 1px solid var(--sage-200); border-radius: 6px; font: inherit; font-size: 0.85rem; outline: none; background: var(--surface); color: var(--text-primary); }}
        .suggest-row input:focus {{ border-color: var(--accent-lavender); }}
        .suggest-row button {{ padding: 0.5rem 1rem; background: var(--sage-600); color: white; border: none; border-radius: 6px; font: inherit; font-size: 0.85rem; font-weight: 500; cursor: pointer; white-space: nowrap; }}
        .suggest-row button:hover {{ background: var(--sage-700); }}
        .suggest-results {{ margin-top: 0.5rem; font-size: 0.85rem; }}
        .suggest-results .result-item {{ display: flex; justify-content: space-between; align-items: center; padding: 0.4rem 0.75rem; background: var(--sage-50); border: 1px solid var(--sage-100); border-radius: 6px; margin-bottom: 0.35rem; }}
        .suggest-results .result-item .add-btn {{ background: var(--accent-lavender); color: white; border: none; border-radius: 4px; padding: 0.2rem 0.6rem; font-size: 0.8rem; font-weight: 500; cursor: pointer; }}
        .suggest-status {{ margin-top: 0.5rem; padding: 0.5rem 0.75rem; border-radius: 6px; font-size: 0.85rem; display: none; }}
        .suggest-status.success {{ display: block; background: rgba(102, 187, 106, 0.12); color: #66bb6a; }}
        .suggest-status.error {{ display: block; background: rgba(239, 83, 80, 0.12); color: #ef5350; }}

        .archive-link {{
            text-align: center;
            margin-top: 2rem;
            padding-top: 1.5rem;
            border-top: 1px solid var(--sage-100);
        }}

        .archive-link a {{
            color: var(--accent-lavender);
            text-decoration: none;
            font-weight: 500;
        }}

        .archive-link a:hover {{
            text-decoration: underline;
        }}

        footer {{
            max-width: 900px;
            margin: 3rem auto 0;
            padding: 2rem;
            text-align: center;
            color: var(--text-muted);
            font-size: 0.9rem;
            border-top: 1px solid var(--sage-100);
        }}

        @media (max-width: 768px) {{
            main {{
                padding: 1rem;
            }}

            .digest-content {{
                padding: 1.5rem;
            }}

            .page-header h1 {{
                font-size: 1.75rem;
            }}

            .digest-meta {{
                flex-direction: column;
                gap: 0.5rem;
            }}
        }}
    </style>
</head>
<body>
    <div class="bg-gradient"></div>

    <header>
        <div class="header-content">
            <a href="../index.html" class="back-link">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M19 12H5M12 19l-7-7 7-7"/>
                </svg>
                Back to Dashboard
            </a>
            <div class="logo">
                <div class="logo-icon">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <path d="M12 2L2 7l10 5 10-5-10-5z"/>
                        <path d="M2 17l10 5 10-5"/>
                        <path d="M2 12l10 5 10-5"/>
                    </svg>
                </div>
                <span class="logo-text">Sage</span>
            </div>
        </div>
    </header>

    <main>
        <div class="page-header">
            <div class="tool-badge">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
                    <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
                </svg>
                Literature Monitor
            </div>
            <h1>Bi-Weekly Literature Digest</h1>
            <p>Pediatric ID &amp; Antimicrobial Stewardship</p>
            <div class="digest-meta">
                <span>
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <rect x="3" y="4" width="18" height="18" rx="2" ry="2"/>
                        <line x1="16" y1="2" x2="16" y2="6"/>
                        <line x1="8" y1="2" x2="8" y2="6"/>
                        <line x1="3" y1="10" x2="21" y2="10"/>
                    </svg>
                    {digest_data['date_range']}
                </span>
                <span>
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <circle cx="12" cy="12" r="10"/>
                        <polyline points="12 6 12 12 16 14"/>
                    </svg>
                    Generated {_generated_on(digest_data)}
                </span>
            </div>
        </div>

        <div class="scan-summary">
            <span class="stat">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>
                <strong>14-day window</strong> {digest_data['date_range']}
            </span>
            <span class="stat">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>
                <button class="journals-toggle" onclick="toggleJournals()"><strong>{len(JOURNAL_LIST)} journals</strong> scanned</button>
            </span>
            <span class="stat">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                <strong>{total} articles</strong> reviewed
            </span>
            <span class="stat">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
                <strong>{oa} open access</strong> &middot; {pw} paywalled
            </span>
        </div>

        <div class="journals-panel" id="journalsPanel">
            <h3>Journals Searched</h3>
            <div class="journal-grid">
                {journal_chips}
            </div>
            <div class="suggest-box">
                <label>Suggest a journal to add to the scan list</label>
                <div class="suggest-row">
                    <input type="text" id="journalSearch" placeholder="Search PubMed journals..." oninput="searchJournals(this.value)">
                    <button id="searchBtn" onclick="searchJournals(document.getElementById('journalSearch').value)">Search</button>
                </div>
                <div class="suggest-results" id="suggestResults"></div>
                <div class="suggest-status" id="suggestStatus"></div>
            </div>
        </div>

        <div class="digest-content" id="digestContent">
            {markdown_to_html(digest_data['content'])}
        </div>

        <div class="archive-link">
            <a href="archive.html">View Past Digests &rarr;</a>
        </div>
    </main>

    <footer>
        <p>Sage Project &middot; Literature Monitor &middot; Bi-weekly digest for pediatric ID specialists</p>
    </footer>

    <script>
    function toggleJournals() {{
        document.getElementById('journalsPanel').classList.toggle('open');
    }}
    let searchTimeout = null;
    function searchJournals(query) {{
        clearTimeout(searchTimeout);
        const results = document.getElementById('suggestResults');
        const status = document.getElementById('suggestStatus');
        status.className = 'suggest-status';
        if (!query || query.length < 3) {{ results.innerHTML = ''; return; }}
        searchTimeout = setTimeout(async () => {{
            results.innerHTML = '<span style="color:var(--text-muted)">Searching medical journals...</span>';
            try {{
                const searchUrl = `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=nlmcatalog&term=${{encodeURIComponent(query)}}[Title]+AND+serial[tp]&retmax=10&retmode=json`;
                const resp = await fetch(searchUrl);
                const data = await resp.json();
                const ids = data.esearchresult?.idlist || [];
                if (!ids.length) {{ results.innerHTML = '<span style="color:var(--text-muted)">No journals found. Try a shorter name.</span>'; return; }}
                const sUrl = `https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=nlmcatalog&id=${{ids.join(',')}}&retmode=json`;
                const sResp = await fetch(sUrl);
                const sData = await sResp.json();
                let html = '';
                for (const id of ids) {{
                    const item = sData.result?.[id];
                    if (!item) continue;
                    const te = (item.titlemainlist || [])[0];
                    const title = (te?.title || item.medlineta || 'Unknown').replace(/\\.$/, '');
                    const abbr = item.medlineta || '';
                    html += `<div class="result-item"><span class="journal-name">${{title}}${{abbr && abbr !== title ? ' <em style="color:var(--text-muted);font-size:0.8rem">(' + abbr + ')</em>' : ''}}</span><button class="add-btn" onclick="suggestJournal(this, '${{title.replace(/'/g, "\\\\'")}}', '${{abbr.replace(/'/g, "\\\\'")}}')">+ Add</button></div>`;
                }}
                results.innerHTML = html || '<span style="color:var(--text-muted)">No journals found.</span>';
            }} catch (e) {{
                results.innerHTML = '<span style="color:#c41e3a">Search failed.</span>';
            }}
        }}, 400);
    }}
    function suggestJournal(btn, title, abbr) {{
        const status = document.getElementById('suggestStatus');
        const suggestions = JSON.parse(localStorage.getItem('sage_journal_suggestions') || '[]');
        if (suggestions.some(s => s.title === title)) {{
            status.textContent = `"${{title}}" already suggested.`;
            status.className = 'suggest-status error';
            return;
        }}
        suggestions.push({{ title, abbr, suggested_at: new Date().toISOString() }});
        localStorage.setItem('sage_journal_suggestions', JSON.stringify(suggestions));
        btn.outerHTML = '<span class="added">Added</span>';
        status.textContent = `"${{title}}" queued — will be included in the next digest run after review.`;
        status.className = 'suggest-status success';
    }}
    </script>
</body>
</html>'''
    
    return html_content


def generate_html_page(digest_data):
    """Write literature-monitor/index.html for the newest digest, plus its permanent archive copy."""
    html_content = build_html_page(digest_data)
    with open("literature-monitor/index.html", "w", encoding="utf-8") as f:
        f.write(html_content)
    print("Updated literature-monitor/index.html")
    write_digest_page(digest_data, html_content)


def write_digest_page(digest_data, html_content=None):
    """literature-monitor/digests/<date>.html: the page for one digest (archive.html and related-review
    links point here). <base href="../"> keeps the page's relative links working from the subfolder."""
    if html_content is None:
        html_content = build_html_page(digest_data)
    page = html_content.replace("<head>", '<head>\n    <base href="../">', 1)
    path = f"literature-monitor/digests/{digest_data['date']}.html"
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote {path}")


if __name__ == "__main__":
    _configure_stdio_utf8()

    # Generate the digest
    digest_content = generate_digest()

    # Save the digest (JSON and HTML)
    save_digest(digest_content)

    # Download PDFs for open access articles
    print("\n" + "="*50)
    print("Downloading open access PDFs...")
    print("="*50)
    downloaded_pdfs = download_all_pdfs(digest_content)
    print(f"\nDownloaded {len(downloaded_pdfs)} PDFs")

    print("\n✅ Bi-weekly digest generation complete!")
