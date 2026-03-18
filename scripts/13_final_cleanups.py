"""
Script 13: Final cleanups and regenerate coverage report.

Drops unwanted columns, exports cleaned files, and rebuilds the
coverage report so it reflects the post-PaperQA state.

Usage:
    python scripts/13_final_cleanups.py
"""
import os
import sys
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

INPUT_PATH = os.path.join(PROJECT_ROOT, "gold_standard_table_cleaned.csv")
OUTPUT_CSV = os.path.join(PROJECT_ROOT, "gold_standard_table_cleaned.csv")
OUTPUT_PARQUET = os.path.join(PROJECT_ROOT, "gold_standard_table_cleaned.parquet")
COVERAGE_CSV = os.path.join(PROJECT_ROOT, "coverage_report.csv")
COVERAGE_HTML = os.path.join(PROJECT_ROOT, "coverage_report.html")

COLUMNS_TO_DROP = ["pmid_or_doi", "total_sample_size"]

SOURCE_MAP = {
    "drug_name": "drugs table", "drug_moa_id": "drugs table",
    "drug_description": "drugs table", "rx_normalized_name": "drugs table",
    "fda_approved": "drugs table", "ema_approved": "drugs table",
    "pmda_approved": "drugs table", "drugbank_id_clean": "drugs table",
    "nct_ids": "studies table", "trial_phases": "studies table",
    "current_statuses": "studies table", "num_trials": "studies table",
    "study_source": "studies table", "age_range": "studies table",
    "sex": "studies table", "total_sample_size": "studies table",
    "disease_indications": "conditions table",
    "condition_mesh_ids": "conditions table",
    "dose_range": "dispositions (parsed)", "dose_unit": "dispositions (parsed)",
    "routes": "dispositions (parsed)", "frequencies": "dispositions (parsed)",
    "is_used_in_combination": "dispositions (parsed)",
    "adverse_event_names": "adverse_events table",
    "ae_frequency_data": "adverse_events table",
    "severity_grades": "adverse_events table",
    "ae_count": "adverse_events table", "serious_ae_count": "adverse_events table",
    "has_high_grade": "adverse_events table",
    "primary_toxic_organ_system": "derived (MedDRA)",
    "high_grade_toxicity_present": "derived (MedDRA)",
    "has_dlt": "PaperQA", "dlt_description": "PaperQA",
    "mtd_value": "PaperQA", "rp2d_value": "PaperQA",
    "dose_toxicity_pattern": "PaperQA",
    "source_type": "relations table", "pdf_source": "relations table",
}

print("=" * 60)
print("STEP 13: Final Cleanups & Coverage Report")
print("=" * 60)

df = pd.read_csv(INPUT_PATH)
print(f"Input: {len(df):,} drugs, {len(df.columns)} columns")

drop_cols = [c for c in COLUMNS_TO_DROP if c in df.columns]
if drop_cols:
    df.drop(columns=drop_cols, inplace=True)
    print(f"Dropped columns: {drop_cols}")

df.to_csv(OUTPUT_CSV, index=False)
df.to_parquet(OUTPUT_PARQUET, index=False)
print(f"Saved: {OUTPUT_CSV}")
print(f"Saved: {OUTPUT_PARQUET}")

# ── Coverage report ──
print(f"\nCoverage Report")
print(f"{'=' * 70}")
print(f"{'Column':<35} {'Filled':>8} {'Total':>8} {'Coverage':>10} {'Source':>20}")
print(f"{'-' * 70}")

coverage_data = []
for col in df.columns:
    filled = int(df[col].notna().sum())
    if df[col].dtype == "bool":
        filled = int(df[col].sum())
    total = len(df)
    pct = filled / total * 100
    source = SOURCE_MAP.get(col, "other")
    status = "✓" if pct > 50 else "△" if pct > 10 else "✗"
    print(f"  {status} {col:<33} {filled:>8,} {total:>8,} {pct:>9.1f}% {source:>20}")
    coverage_data.append({
        "column": col, "filled": filled, "total": total,
        "coverage_pct": round(pct, 1), "source": source,
    })

coverage_df = pd.DataFrame(coverage_data)
coverage_df.to_csv(COVERAGE_CSV, index=False)
print(f"\nSaved: {COVERAGE_CSV}")

# HTML report
html_content = f"""<!DOCTYPE html>
<html>
<head>
    <title>Coverage Report</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; margin: 40px; background: #f5f5f5; }}
        h1 {{ color: #333; }}
        .meta {{ color: #666; margin-bottom: 20px; }}
        table {{ border-collapse: collapse; width: 100%; background: white; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
        th {{ background: #2d2d2d; color: white; padding: 12px 16px; text-align: left; }}
        td {{ padding: 10px 16px; border-bottom: 1px solid #eee; }}
        tr:hover {{ background: #f9f9f9; }}
        .good {{ color: #4CAF50; }}
        .mid {{ color: #FF9800; }}
        .low {{ color: #f44336; }}
        .summary {{ background: white; padding: 20px; margin-bottom: 20px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
    </style>
</head>
<body>
    <h1>Tahoe — Gold Standard Table Coverage Report</h1>
    <div class="meta">Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')} | Total drugs: {len(df):,}</div>
    <div class="summary">
        <h3>Summary</h3>
        <p>Columns with &gt;50% coverage: <strong>{sum(1 for r in coverage_data if r['coverage_pct'] > 50)}</strong> / {len(coverage_data)}</p>
    </div>
    <table>
        <tr><th>Column</th><th>Coverage</th><th>Filled / Total</th><th>Source</th></tr>
"""

for row in coverage_data:
    pct = row["coverage_pct"]
    color = "#4CAF50" if pct > 50 else "#FF9800" if pct > 10 else "#f44336"
    color_class = "good" if pct > 50 else "mid" if pct > 10 else "low"
    html_content += f"""        <tr>
            <td><strong>{row['column']}</strong></td>
            <td>
                <div style="width:200px;background:#e0e0e0;border-radius:3px;overflow:hidden;">
                    <div style="width:{min(pct,100)}%;height:20px;background:{color};"></div>
                </div>
                <span class="{color_class}">{pct:.1f}%</span>
            </td>
            <td>{row['filled']:,} / {row['total']:,}</td>
            <td>{row['source']}</td>
        </tr>
"""

html_content += "    </table>\n</body>\n</html>"

with open(COVERAGE_HTML, "w") as f:
    f.write(html_content)
print(f"Saved: {COVERAGE_HTML}")

print(f"\n{'=' * 60}")
print("DONE")
print(f"{'=' * 60}")
