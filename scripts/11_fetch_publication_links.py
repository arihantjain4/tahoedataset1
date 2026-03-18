"""
Script 11: Fetch publication links from ClinicalTrials.gov for each NCT ID.

Queries the ClinicalTrials.gov API v2 for the referencesModule of each trial,
extracts PMIDs (→ PubMed URLs) and citations. Output is saved for later use
with PaperQA to fill Phase 2 columns (has_dlt, mtd_value, rp2d_value, etc.).

Usage:
    python scripts/11_fetch_publication_links.py
"""
import os
import sys
import time
import requests
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CTGOV_API = "https://clinicaltrials.gov/api/v2/studies"
PUBMED_URL = "https://pubmed.ncbi.nlm.nih.gov"

print("=" * 60)
print("STEP 11: Fetch Publication Links from ClinicalTrials.gov")
print("=" * 60)

# Load the final gold standard table
df = pd.read_csv(os.path.join(PROJECT_ROOT, "gold_standard_table.csv"))
all_nct_ids = set()
for nct_str in df["nct_ids"].dropna():
    for nct_id in nct_str.split("; "):
        nct_id = nct_id.strip()
        if nct_id.startswith("NCT"):
            all_nct_ids.add(nct_id)

print(f"Unique NCT IDs to query: {len(all_nct_ids):,}")

# Fetch references for each NCT ID
results = []
errors = []
for i, nct_id in enumerate(sorted(all_nct_ids), 1):
    if i % 100 == 0 or i == 1:
        print(f"  Fetching {i}/{len(all_nct_ids)}: {nct_id}")

    try:
        resp = requests.get(
            f"{CTGOV_API}/{nct_id}",
            params={"fields": "protocolSection.referencesModule"},
            timeout=15,
        )
        if resp.status_code == 404:
            continue
        resp.raise_for_status()
        data = resp.json()

        refs = (
            data.get("protocolSection", {})
            .get("referencesModule", {})
            .get("references", [])
        )
        for ref in refs:
            row = {
                "nct_id": nct_id,
                "pmid": ref.get("pmid"),
                "citation": ref.get("citation"),
                "ref_type": ref.get("type"),
            }
            if row["pmid"]:
                row["pubmed_url"] = f"{PUBMED_URL}/{row['pmid']}/"
            else:
                row["pubmed_url"] = None
            results.append(row)

    except Exception as e:
        errors.append({"nct_id": nct_id, "error": str(e)})

    # Rate limit: ~5 requests/sec
    time.sleep(0.2)

# Save results
refs_df = pd.DataFrame(results)
out_path = os.path.join(PROJECT_ROOT, "publication_links.csv")
refs_df.to_csv(out_path, index=False)

print(f"\nDone.")
print(f"  NCT IDs queried: {len(all_nct_ids):,}")
print(f"  References found: {len(refs_df):,}")
print(f"  With PMID (PubMed link): {refs_df['pmid'].notna().sum():,}")
print(f"  Without PMID (citation only): {refs_df['pmid'].isna().sum():,}")
print(f"  Errors: {len(errors)}")
print(f"  Saved to: {out_path}")

if errors:
    err_path = os.path.join(PROJECT_ROOT, "publication_fetch_errors.csv")
    pd.DataFrame(errors).to_csv(err_path, index=False)
    print(f"  Errors saved to: {err_path}")
