"""
Script 12: Fill missing Phase 2 columns using PaperQA + PubMed publications.

For each drug with missing fields (has_dlt, dlt_description, mtd_value,
rp2d_value, dose_toxicity_pattern, severity_grades), this script:
  1. Finds linked publications via publication_links.csv
  2. Fetches full text (PMC) or abstracts (PubMed) for those publications
  3. Uses PaperQA to extract answers from the literature
  4. Updates gold_standard_table.csv with the extracted values

Resumable: saves progress after each drug to a JSON checkpoint file.

Requirements:
    pip install paper-qa sentence-transformers

    Set OPENAI_API_KEY in .env (uses OpenAI gpt-4.1-nano + text-embedding-3-large).

Usage:
    python scripts/12_fill_with_paperqa.py
    python scripts/12_fill_with_paperqa.py --limit 10      # process only 10 drugs
    python scripts/12_fill_with_paperqa.py --reset          # discard checkpoint
    python scripts/12_fill_with_paperqa.py --workers 15     # higher concurrency
"""
import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

# Suppress httpx async cleanup "Event loop is closed" warnings
import warnings
warnings.filterwarnings("ignore", message=".*Event loop is closed.*")
warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*was never awaited.*")
logging.getLogger("httpx").setLevel(logging.CRITICAL)
logging.getLogger("httpcore").setLevel(logging.CRITICAL)
logging.getLogger("litellm").setLevel(logging.CRITICAL)

from dotenv import load_dotenv
import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Load .env from project root
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

# ── Config ──
CHECKPOINT_PATH = os.path.join(PROJECT_ROOT, "paperqa_checkpoint.json")
OUTPUT_PATH = os.path.join(PROJECT_ROOT, "gold_standard_table_cleaned.csv")
PUBLINKS_PATH = os.path.join(PROJECT_ROOT, "publication_links.csv")
PDF_CACHE_DIR = os.path.join(PROJECT_ROOT, "data", "pdfs")
os.makedirs(PDF_CACHE_DIR, exist_ok=True)

# Max publications to process per drug (to control cost/time)
MAX_PUBS_PER_DRUG = 10

# PubMed/PMC endpoints
EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"

# Regex for extracting DOI from citation text (greedy, then strip trailing punct)
DOI_RE = re.compile(r'doi:\s*(10\.\S+)', re.IGNORECASE)

# Phase 2 target columns
PHASE2_COLS = [
    "has_dlt", "dlt_description", "mtd_value",
    "rp2d_value", "dose_toxicity_pattern", "severity_grades",
]

COMBINED_QUESTION_TEMPLATE = (
    "For the drug {drug}, extract ALL of the following from the literature. "
    "Return ONLY a valid JSON object with these exact keys and no other text:\n\n"
    '- "has_dlt": "Yes", "No", or "Not reported" — were any dose-limiting toxicities (DLTs) reported?\n'
    '- "dlt_description": Brief list of DLTs reported, or "None reported"\n'
    '- "mtd_value": Maximum tolerated dose (MTD) as numeric value with units, or "Not reported"\n'
    '- "rp2d_value": Recommended phase 2 dose (RP2D) as numeric value with units, or "Not reported"\n'
    '- "dose_toxicity_pattern": 1-2 sentence description of the dose-toxicity relationship '
    '(did toxicity increase with dose?), or "Not reported"\n'
    '- "severity_grades": CTCAE severity grade distribution '
    '(e.g. "Grade 1-2: 60%, Grade 3-4: 25%"), or "Not reported"\n\n'
    "Return ONLY valid JSON, no markdown fences, no explanation."
)


# ── Shared session for institutional access (UPenn via AirPennNet) ──
# When connected to AirPennNet, UPenn's network authenticates you automatically
# for journal access. We use a single session with browser-like headers.
_session = requests.Session()
_session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,text/html,application/xhtml+xml,*/*",
})


def _save_if_pdf(resp: requests.Response, pdf_path: str) -> str | None:
    """Save response content if it looks like a valid PDF."""
    if b"%PDF" in resp.content[:10] and len(resp.content) > 1000:
        with open(pdf_path, "wb") as f:
            f.write(resp.content)
        return pdf_path
    return None


def _extract_doi(citation: str) -> str | None:
    """Extract DOI from citation text."""
    m = DOI_RE.search(citation)
    if m:
        return m.group(1).rstrip('.,;:')
    return None


def _lookup_doi_from_pmid(pmid: str) -> str | None:
    """Look up DOI from PMID via NCBI EFetch XML."""
    try:
        resp = _session.get(
            EFETCH_URL,
            params={"db": "pubmed", "id": pmid, "rettype": "xml", "retmode": "xml"},
            timeout=15,
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        doi_el = root.find('.//ArticleIdList/ArticleId[@IdType="doi"]')
        if doi_el is not None and doi_el.text:
            return doi_el.text.strip()
    except Exception:
        pass
    return None


def _resolve_doi_url(doi: str) -> str | None:
    """Resolve a DOI to its landing page URL (follows redirects)."""
    try:
        resp = _session.head(f"https://doi.org/{doi}", allow_redirects=True, timeout=10)
        return resp.url
    except Exception:
        return None


# ── Helper: Download PDF from PMC via Europe PMC ──
def download_pdf_pmc(pmid: str) -> str | None:
    """Try PMC open access: PMID → PMCID → Europe PMC PDF."""
    pdf_path = os.path.join(PDF_CACHE_DIR, f"{pmid}.pdf")
    if os.path.exists(pdf_path):
        return pdf_path
    try:
        resp = _session.get(IDCONV_URL, params={"ids": pmid, "format": "json"}, timeout=10)
        resp.raise_for_status()
        records = resp.json().get("records", [])
        if not records or "pmcid" not in records[0]:
            return None
        pmcid = records[0]["pmcid"]
        url = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf"
        resp = _session.get(url, timeout=30)
        resp.raise_for_status()
        return _save_if_pdf(resp, pdf_path)
    except Exception:
        pass
    return None


# ── Helper: Download PDF via Unpaywall (legal open access) ──
def download_pdf_unpaywall(pmid: str, citation: str = "") -> str | None:
    """Try Unpaywall API: extract DOI from citation → find OA PDF."""
    pdf_path = os.path.join(PDF_CACHE_DIR, f"{pmid}.pdf")
    if os.path.exists(pdf_path):
        return pdf_path

    doi = _extract_doi(citation)
    if not doi:
        doi = _lookup_doi_from_pmid(pmid)
    if not doi:
        return None
    try:
        resp = _session.get(
            f"https://api.unpaywall.org/v2/{doi}",
            params={"email": "unpaywall@impactstory.org"},
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        best = data.get("best_oa_location") or {}
        pdf_url = best.get("url_for_pdf")
        if not pdf_url:
            return None
        resp = _session.get(pdf_url, timeout=30)
        resp.raise_for_status()
        return _save_if_pdf(resp, pdf_path)
    except Exception:
        pass
    return None


# ── Helper: Download PDF via institutional access (UPenn / AirPennNet) ──
# Many publishers serve PDFs on a parent platform (e.g., Lancet articles live
# on ScienceDirect). When connected to AirPennNet, the university IP grants
# access. We try the publisher-specific PDF URL patterns, then fall back to
# the DOI landing page with common PDF link conventions.

# Map publisher domains → PDF URL builder.
# Each entry: (domain_substring, function(doi, landing_url) → [candidate_pdf_urls])
def _sciencedirect_urls(doi: str, landing_url: str) -> list[str]:
    """ScienceDirect hosts Lancet, Cell, etc. PII-based PDF endpoint."""
    urls = []
    # Direct /doi/pdf/ pattern
    urls.append(f"https://www.sciencedirect.com/science/article/pii/pdf/{doi}")
    # Extract PII from landing URL: /science/article/pii/S0140673620301835
    import re as _re
    pii_match = _re.search(r'/pii/(S\w+)', landing_url)
    if pii_match:
        pii = pii_match.group(1)
        urls.append(f"https://www.sciencedirect.com/science/article/pii/{pii}/pdf")
        urls.append(f"https://www.sciencedirect.com/science/article/pii/{pii}/pdfft")
    return urls


def _wiley_urls(doi: str, landing_url: str) -> list[str]:
    return [f"https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}"]


def _springer_urls(doi: str, landing_url: str) -> list[str]:
    return [
        f"https://link.springer.com/content/pdf/{doi}.pdf",
        landing_url.replace("/article/", "/content/pdf/") + ".pdf" if "/article/" in landing_url else "",
    ]


def _nature_urls(doi: str, landing_url: str) -> list[str]:
    return [landing_url.rstrip("/") + ".pdf"]


def _nejm_urls(doi: str, landing_url: str) -> list[str]:
    return [landing_url.replace("/full/", "/pdf/"), f"https://www.nejm.org/doi/pdf/{doi}"]


def _oup_urls(doi: str, landing_url: str) -> list[str]:
    """Oxford University Press (JCO, JAMA sub-journals hosted here)."""
    return [landing_url.rstrip("/") + "?redirect=pdf"]


def _aacr_urls(doi: str, landing_url: str) -> list[str]:
    """AACR journals (Cancer Research, Clinical Cancer Research)."""
    return [landing_url.replace(".abstract", ".full.pdf"), landing_url + ".full.pdf"]


def _asco_urls(doi: str, landing_url: str) -> list[str]:
    """ASCO (Journal of Clinical Oncology)."""
    return [f"https://ascopubs.org/doi/pdfdirect/{doi}"]


def _bmj_urls(doi: str, landing_url: str) -> list[str]:
    return [landing_url.rstrip("/") + ".full.pdf"]


def _taylor_francis_urls(doi: str, landing_url: str) -> list[str]:
    return [f"https://www.tandfonline.com/doi/pdf/{doi}"]


PUBLISHER_PDF_STRATEGIES = [
    ("sciencedirect.com", _sciencedirect_urls),
    ("thelancet.com", _sciencedirect_urls),    # Lancet → ScienceDirect
    ("cell.com", _sciencedirect_urls),          # Cell Press → ScienceDirect
    ("wiley.com", _wiley_urls),
    ("springer.com", _springer_urls),
    ("nature.com", _nature_urls),
    ("nejm.org", _nejm_urls),
    ("oup.com", _oup_urls),
    ("academic.oup.com", _oup_urls),
    ("jamanetwork.com", _oup_urls),
    ("aacrjournals.org", _aacr_urls),
    ("ascopubs.org", _asco_urls),
    ("bmj.com", _bmj_urls),
    ("tandfonline.com", _taylor_francis_urls),
]


def download_pdf_institutional(pmid: str, citation: str = "") -> str | None:
    """
    Download PDF using UPenn institutional access via AirPennNet.

    Strategy: resolve DOI → detect publisher → try publisher-specific PDF URLs.
    Falls back to generic /doi/pdf/ pattern. UPenn's network IP grants access.
    """
    pdf_path = os.path.join(PDF_CACHE_DIR, f"{pmid}.pdf")
    if os.path.exists(pdf_path):
        return pdf_path

    doi = _extract_doi(citation)
    if not doi:
        doi = _lookup_doi_from_pmid(pmid)
    if not doi:
        return None

    landing_url = _resolve_doi_url(doi)
    if not landing_url:
        return None

    # Build candidate PDF URLs from publisher-specific strategies
    candidate_urls = []
    for domain, url_builder in PUBLISHER_PDF_STRATEGIES:
        if domain in landing_url.lower():
            candidate_urls.extend(url_builder(doi, landing_url))
            break

    # Generic fallbacks that work for many publishers
    candidate_urls.extend([
        f"https://doi.org/{doi}",  # some resolve directly to PDF with right headers
        landing_url.rstrip("/") + ".pdf",
    ])

    # Try each candidate URL
    for url in candidate_urls:
        if not url:
            continue
        try:
            resp = _session.get(url, timeout=30, allow_redirects=True)
            if resp.status_code == 200:
                result = _save_if_pdf(resp, pdf_path)
                if result:
                    return result
        except Exception:
            continue

    return None


# ── Helper: Fetch PubMed abstract (last resort fallback) ──
def fetch_pubmed_abstract(pmid: str) -> str | None:
    """Fetch abstract text for a PMID via NCBI EFetch."""
    txt_path = os.path.join(PDF_CACHE_DIR, f"{pmid}_abstract.txt")
    if os.path.exists(txt_path):
        return txt_path
    try:
        resp = _session.get(
            EFETCH_URL,
            params={"db": "pubmed", "id": pmid, "rettype": "abstract", "retmode": "text"},
            timeout=15,
        )
        resp.raise_for_status()
        text = resp.text.strip()
        if len(text) > 50:
            with open(txt_path, "w") as f:
                f.write(text)
            return txt_path
    except Exception:
        pass
    return None


# ── Build PaperQA Docs for a drug ──
GEMINI_LLM_NAME = "gemini-2.5-flash"
GEMINI_EMBED_NAME = "models/gemini-embedding-001"


def create_docs_object():
    from paperqa import Docs, LangchainLLMModel, LangchainEmbeddingModel, NumpyVectorStore
    from langchain_google_genai import ChatGoogleGenerativeAI, GoogleGenerativeAIEmbeddings

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise EnvironmentError("Set GEMINI_API_KEY in .env")

    print(f"  LLM: {GEMINI_LLM_NAME} | Embedding: {GEMINI_EMBED_NAME}")

    llm_client = ChatGoogleGenerativeAI(model=GEMINI_LLM_NAME, google_api_key=api_key, temperature=0.1)
    embed_client = GoogleGenerativeAIEmbeddings(model=GEMINI_EMBED_NAME, google_api_key=api_key)

    llm_model = LangchainLLMModel(name=GEMINI_LLM_NAME)
    embed_model = LangchainEmbeddingModel()
    texts_index = NumpyVectorStore(embedding_model=embed_model)
    docs_index = NumpyVectorStore(embedding_model=embed_model)

    docs = Docs(
        llm_model=llm_model,
        summary_llm_model=llm_model,
        texts_index=texts_index,
        docs_index=docs_index,
        client=llm_client,
        embedding_client=embed_client,
    )
    return docs, None


# ── Gather documents for a drug ──
def gather_docs_for_drug(drug_nct_ids: list[str], pub_df: pd.DataFrame) -> list[tuple[str, str, str]]:
    """
    For a drug's NCT IDs, find publications and fetch full-text PDFs.
    Strategy: PMC open access → Unpaywall → institutional (UPenn) → PubMed abstract.
    Returns list of (file_path, citation, source) tuples where source is one of:
        "pmc", "unpaywall", "institutional", "abstract_only"
    """
    drug_pubs = pub_df[pub_df["nct_id"].isin(drug_nct_ids)].copy()
    drug_pubs = drug_pubs.sort_values("pmid", ascending=False).head(MAX_PUBS_PER_DRUG)

    doc_files = []
    for _, pub in drug_pubs.iterrows():
        pmid = pub.get("pmid")
        citation = str(pub.get("citation", ""))

        if pd.isna(pmid):
            continue
        pmid = str(int(pmid))

        # Already cached?
        pdf_path = os.path.join(PDF_CACHE_DIR, f"{pmid}.pdf")
        if os.path.exists(pdf_path):
            doc_files.append((pdf_path, citation, "cached_pdf"))
            continue

        # 1. Try PMC open access (Europe PMC)
        path = download_pdf_pmc(pmid)
        if path:
            doc_files.append((path, citation, "pmc"))
            continue

        # 2. Try Unpaywall (legal open access)
        path = download_pdf_unpaywall(pmid, citation)
        if path:
            doc_files.append((path, citation, "unpaywall"))
            continue

        # 3. Try institutional access (UPenn via AirPennNet)
        path = download_pdf_institutional(pmid, citation)
        if path:
            doc_files.append((path, citation, "institutional"))
            continue

        # 4. Fall back to PubMed abstract
        path = fetch_pubmed_abstract(pmid)
        if path:
            doc_files.append((path, citation, "abstract_only"))

        time.sleep(0.35)  # rate limit

    return doc_files


# ── Query PaperQA for a single drug ──
def _parse_combined_answer(answer_text: str) -> dict:
    """Parse the combined JSON answer from PaperQA into individual column values."""
    answer_text = answer_text.strip()

    # Strip markdown code fences if present
    if answer_text.startswith("```"):
        lines = answer_text.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        answer_text = "\n".join(lines).strip()

    try:
        raw = json.loads(answer_text)
    except json.JSONDecodeError:
        # Try to extract JSON from surrounding text
        start = answer_text.find("{")
        end = answer_text.rfind("}") + 1
        if start >= 0 and end > start:
            try:
                raw = json.loads(answer_text[start:end])
            except json.JSONDecodeError:
                return {col: None for col in PHASE2_COLS}
        else:
            return {col: None for col in PHASE2_COLS}

    results = {}
    for col in PHASE2_COLS:
        val = raw.get(col)
        if val is None:
            results[col] = None
            continue

        val_str = str(val).strip()
        if col == "has_dlt":
            lower = val_str.lower()
            if "yes" in lower:
                results[col] = True
            elif "no" in lower or "not reported" in lower:
                results[col] = False
            else:
                results[col] = None
        elif val_str.lower() in ("not reported", "none reported", "i cannot answer", "n/a", "none"):
            results[col] = None
        else:
            results[col] = val_str

    return results


MAX_RETRIES = 3

async def _ask_combined(docs, question: str, settings=None) -> dict:
    """Ask the combined question with retry, return parsed dict of all columns."""
    for attempt in range(MAX_RETRIES):
        try:
            if settings:
                answer = await docs.aquery(question, settings=settings)
            else:
                answer = await docs.aquery(question, k=5, max_sources=3, length_prompt="about 200 words")
            answer_text = getattr(answer, 'answer', None) or str(answer)
            return _parse_combined_answer(answer_text)
        except Exception as e:
            err_str = str(e)
            retriable = "timed out" in err_str.lower() or "503" in err_str or "429" in err_str or "unavailable" in err_str.lower()
            if retriable and attempt < MAX_RETRIES - 1:
                wait = 2 ** (attempt + 1)
                print(f"    RETRY {attempt+1}/{MAX_RETRIES} (waiting {wait}s): {e}")
                await asyncio.sleep(wait)
                continue
            print(f"    WARN: Combined query failed: {e}")
            return {col: None for col in PHASE2_COLS}


async def query_drug(drug_name: str, doc_files: list[tuple[str, str, str]]) -> dict:
    """Add docs and ask one combined question extracting all Phase 2 fields at once."""
    docs, settings = create_docs_object()

    for fpath, citation, _source in doc_files:
        try:
            if settings:
                await docs.aadd(Path(fpath), citation=citation, settings=settings)
            else:
                await docs.aadd(Path(fpath), citation=citation)
        except Exception as e:
            print(f"    WARN: Failed to add {fpath}: {e}")

    if not docs.docs:
        return {col: None for col in PHASE2_COLS}

    question = COMBINED_QUESTION_TEMPLATE.format(drug=drug_name)
    return await _ask_combined(docs, question, settings)


async def process_one_drug_async(drug_name: str, nct_ids: list[str], pub_records: list[dict]) -> tuple[str, dict]:
    """Process a single drug. Returns (drug_name, results)."""
    pub_df = pd.DataFrame(pub_records)

    loop = asyncio.get_running_loop()
    doc_files = await loop.run_in_executor(None, gather_docs_for_drug, nct_ids, pub_df)
    if not doc_files:
        return drug_name, {col: None for col in PHASE2_COLS + ["pdf_source"]}

    n_pdfs = sum(1 for f, _, _ in doc_files if f.endswith(".pdf"))
    n_abs = len(doc_files) - n_pdfs
    sources = [s for _, _, s in doc_files]
    print(f"  [{drug_name}] Documents: {len(doc_files)} ({n_pdfs} PDFs, {n_abs} abstracts) sources={sources}")

    try:
        results = await query_drug(drug_name, doc_files)
    except Exception as e:
        print(f"  [{drug_name}] ERROR: {e}")
        results = {col: None for col in PHASE2_COLS}

    source_priority = {"cached_pdf": 0, "pmc": 1, "unpaywall": 2, "institutional": 3, "abstract_only": 4}
    best_source = min(sources, key=lambda s: source_priority.get(s, 99))
    results["pdf_source"] = best_source

    filled = sum(1 for k, v in results.items() if v is not None and k != "pdf_source")
    print(f"  [{drug_name}] Filled: {filled}/{len(PHASE2_COLS)} fields (best source: {best_source})")
    return drug_name, results


# ── Main ──
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Max drugs to process")
    parser.add_argument("--workers", type=int, default=15, help="Concurrent drugs (default 15)")
    parser.add_argument("--reset", action="store_true", help="Discard checkpoint and start fresh")
    parser.add_argument("--retry-empty", action="store_true",
                        help="Re-process drugs where all 5 target fields are None")
    parser.add_argument("--rerun-all", action="store_true",
                        help="Re-process all drugs (keeps checkpoint, overwrites with new results)")
    parser.add_argument("--start", type=int, default=0,
                        help="Skip drugs before this index (1-based, e.g. --start 1955)")
    args = parser.parse_args()

    print("=" * 60)
    print("STEP 12: Fill Phase 2 Columns with PaperQA")
    print("=" * 60)

    # Load data
    df = pd.read_csv(OUTPUT_PATH)
    pub_df = pd.read_csv(PUBLINKS_PATH)
    print(f"Drugs: {len(df):,} | Publications: {len(pub_df):,}")

    # Load checkpoint
    checkpoint = {}
    if os.path.exists(CHECKPOINT_PATH) and not args.reset:
        with open(CHECKPOINT_PATH) as f:
            checkpoint = json.load(f)
        print(f"Resuming from checkpoint ({len(checkpoint):,} drugs already processed)")
    elif args.reset and os.path.exists(CHECKPOINT_PATH):
        os.remove(CHECKPOINT_PATH)
        print("Checkpoint cleared.")

    # Build NCT → drug mapping
    nct_set_with_pubs = set(pub_df["nct_id"].unique())

    TARGET_FIELDS = ["has_dlt", "dlt_description", "mtd_value", "rp2d_value", "dose_toxicity_pattern"]

    def _needs_processing(drug_name):
        if args.rerun_all:
            return True
        if drug_name not in checkpoint:
            return True
        if args.retry_empty:
            entry = checkpoint[drug_name]
            return all(entry.get(f) is None for f in TARGET_FIELDS)
        return False

    # Find drugs that need processing
    drugs_to_process = []
    for idx, row in df.iterrows():
        drug_name = row["drug_name"]
        if not _needs_processing(drug_name):
            continue
        if pd.isna(row.get("nct_ids")):
            continue
        nct_ids = [n.strip() for n in row["nct_ids"].split("; ") if n.strip().startswith("NCT")]
        if not any(n in nct_set_with_pubs for n in nct_ids):
            continue
        drugs_to_process.append((idx, drug_name, nct_ids))

    if args.start > 0:
        drugs_to_process = drugs_to_process[args.start - 1:]
    if args.limit:
        drugs_to_process = drugs_to_process[: args.limit]

    print(f"Drugs to process: {len(drugs_to_process):,}")
    if not drugs_to_process:
        print("Nothing to do.")
        return

    # Build work items
    work_items = []
    for idx, drug_name, nct_ids in drugs_to_process:
        relevant_pubs = pub_df[pub_df["nct_id"].isin(nct_ids)].to_dict("records")
        work_items.append((drug_name, nct_ids, relevant_pubs))

    n_workers = min(args.workers, len(work_items))
    print(f"Workers: {n_workers}")

    async def _run_all():
        sem = asyncio.Semaphore(n_workers)
        done_count = 0

        async def _worker(i, drug_name, nct_ids, pub_records):
            nonlocal done_count
            async with sem:
                print(f"\n--- Drug {i}/{len(work_items)}: {drug_name} ---")
                _, results = await process_one_drug_async(drug_name, nct_ids, pub_records)
                checkpoint[drug_name] = results
                done_count += 1
                with open(CHECKPOINT_PATH, "w") as f:
                    json.dump(checkpoint, f, indent=2, default=str)
                print(f"  Checkpoint saved ({done_count}/{len(work_items)})")

        tasks = [
            _worker(i, dn, nids, pubs)
            for i, (dn, nids, pubs) in enumerate(work_items, 1)
        ]
        await asyncio.gather(*tasks)

    asyncio.run(_run_all())

    # ── Apply results to table ──
    print(f"\n{'=' * 60}")
    print(f"Applying results to {OUTPUT_PATH}...")

    for idx, row in df.iterrows():
        drug_name = row["drug_name"]
        if drug_name in checkpoint:
            for col in PHASE2_COLS + ["pdf_source"]:
                val = checkpoint[drug_name].get(col)
                if val is not None:
                    df.at[idx, col] = val

    df.to_csv(OUTPUT_PATH, index=False)

    # Summary
    print(f"\nResults:")
    for col in PHASE2_COLS:
        filled = df[col].notna().sum()
        print(f"  {col}: {filled}/{len(df)} filled ({filled / len(df) * 100:.1f}%)")

    # Source quality breakdown
    if "pdf_source" in df.columns:
        print(f"\nPDF source breakdown:")
        for src, count in df["pdf_source"].value_counts().items():
            print(f"  {src}: {count} ({count / len(df) * 100:.1f}%)")
        abstract_only = (df["pdf_source"] == "abstract_only").sum()
        print(f"  Full-text rate: {(len(df) - abstract_only) / len(df) * 100:.1f}%")

    print(f"\nSaved to: {OUTPUT_PATH}")
    print(f"Checkpoint: {CHECKPOINT_PATH}")


if __name__ == "__main__":
    main()
