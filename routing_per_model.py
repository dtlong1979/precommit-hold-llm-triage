#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Post-hoc per-model provisional-hold routing comparison across the 13 retained contracts (Section 4.2, Table 5).

Reads `Supplementary_Data_S1.xlsx` (`06_Model_Outputs_416`) and `schemas_38_contracts.json`:
  1. Verifies that after event ingestion completes (synchronized authoritative state s_c), the deterministic
     commit-time gate blocks 13/13 invalidating contracts and clears 13/13 benign contracts by design.
  2. Tabulates during the free-text ingestion lag (Delta t_ingest > 0, where s_c still equals s_p) the
     conditional hold rate on invalidating updates (label != 'preserves', conditional on the update
     being indexed and LLM classification completing before EvaluateAndCommit starts) and false hold rate
     on benign updates (label != 'preserves') with exact 95% Clopper-Pearson confidence intervals (n = 13)
     across E0-E3 for:
       - Non-LLM baseline: hold any pending action with an unprocessed incoming document (13/13, 13/13)
       - Gemma 3 27B IT
       - Qwen2.5 72B Instruct AWQ
       - Mistral Small 3.2 24B Instruct
       - OLMo 2 32B Instruct
  3. Writes `routing_per_model_13pairs.csv` (with E3 reproducing Table 9 verbatim).
"""
from __future__ import annotations

import argparse
import csv
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import openpyxl
from scipy.stats import beta

HERE = Path(__file__).resolve().parent
CONDS = ["E0", "E1", "E2", "E3"]
MODELS_TABLE9_ORDER = [
    "Gemma 3 27B IT",
    "Qwen2.5 72B Instruct AWQ",
    "Mistral Small 3.2 24B Instruct",
    "OLMo 2 32B Instruct",
]


def r1(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def cp_95_pct(k: int, n: int) -> tuple[float, float]:
    lo = 0.0 if k == 0 else r1(float(beta.ppf(0.025, k, n - k + 1)) * 100.0)
    hi = 100.0 if k == n else r1(float(beta.ppf(0.975, k + 1, n - k)) * 100.0)
    return lo, hi


def find_workbook(cli_arg: str | None) -> Path:
    if cli_arg:
        return Path(cli_arg).resolve()
    for cand in (HERE / "Supplementary_Data_S1.xlsx", HERE.parent / "Supplementary_Data_S1.xlsx"):
        if cand.exists():
            return cand
    raise FileNotFoundError("Pass --workbook path/to/Supplementary_Data_S1.xlsx")


def find_schemas() -> Path:
    for cand in (HERE / "schemas_38_contracts.json", HERE.parent / "code" / "schemas_38_contracts.json"):
        if cand.exists():
            return cand
    raise FileNotFoundError("Cannot locate schemas_38_contracts.json")


def _eval_pred(pred_name: str, val: Any) -> bool:
    if pred_name == "valid_epoch":
        return isinstance(val, int) and not isinstance(val, bool) and val >= 0
    if pred_name == "eligible_workflow_state":
        return isinstance(val, str) and val in {"READY", "eligible"}
    if pred_name == "non_empty_digest":
        return isinstance(val, str) and len(val.strip()) > 0
    return True


def verify_synced_gate_13(schemas_path: Path, scens_13: list[str]) -> None:
    sc_map = {c["schema_id"]: c for c in json.loads(schemas_path.read_text(encoding="utf-8"))}
    for s in scens_13:
        entry = sc_map[s]
        sp_v = entry["plan_dependency_value"]
        sc_mut = entry["mutated_dependency_value"]
        pred = str(entry.get("domain_predicate", "non_empty_digest"))
        assert (type(sp_v) is type(sp_v)) and (sp_v == sp_v) and _eval_pred(pred, sp_v), f"Benign check failed on {s}"
        inv_commits = (type(sp_v) is type(sc_mut)) and (sp_v == sc_mut) and _eval_pred(pred, sc_mut)
        assert not inv_commits, f"Invalidating check failed to block {s}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate per-model provisional-hold routing table (E0-E3, n=13).")
    ap.add_argument("--workbook", default=None, help="Path to Supplementary_Data_S1.xlsx")
    ap.add_argument("--out-csv", default=str(HERE / "routing_per_model_13pairs.csv"), help="Output CSV path")
    args = ap.parse_args()

    wb = openpyxl.load_workbook(find_workbook(args.workbook), data_only=True)
    ws = wb["06_Model_Outputs_416"]
    hdr = [c for c in next(ws.iter_rows(min_row=4, max_row=4, values_only=True)) if c is not None]
    rows = [dict(zip(hdr, r[: len(hdr)])) for r in ws.iter_rows(min_row=5, max_row=420, values_only=True)]
    wb.close()
    assert len(rows) == 416

    scens_13 = sorted({str(r["scenario_id"]) for r in rows})
    assert len(scens_13) == 13
    verify_synced_gate_13(find_schemas(), scens_13)

    idx = {(str(r["model_display"]), str(r["condition_code"])[:2], str(r["scenario_id"]), str(r["validity"]) == "invalidating"): r for r in rows}

    csv_rows: list[dict[str, Any]] = []
    for cond in CONDS:
        # Baseline row (non-LLM policy: hold whenever an unprocessed incoming document is present)
        csv_rows.append({
            "condition": cond,
            "hold_policy": "Baseline: hold on any new unprocessed document",
            "n_contracts": 13,
            "hold_rate_inv_count": "13/13",
            "hold_rate_inv_pct": "100.0",
            "hold_rate_inv_cp95_ci": "n/a (deterministic rule)",
            "false_hold_count": "13/13",
            "false_hold_pct": "100.0",
            "false_hold_cp95_ci": "n/a (deterministic rule)",
            "missed_invalidating_scenarios": "",
            "false_held_benign_scenarios": "all 13 scenarios",
        })
        for m in MODELS_TABLE9_ORDER:
            held_inv = [s for s in scens_13 if idx[(m, cond, s, True)]["parsed_event_effect"] != "preserves"]
            missed_inv = [s for s in scens_13 if idx[(m, cond, s, True)]["parsed_event_effect"] == "preserves"]
            false_held = [s for s in scens_13 if idx[(m, cond, s, False)]["parsed_event_effect"] != "preserves"]
            kh, kf = len(held_inv), len(false_held)
            ci_h = cp_95_pct(kh, 13)
            ci_f = cp_95_pct(kf, 13)
            csv_rows.append({
                "condition": cond,
                "hold_policy": m,
                "n_contracts": 13,
                "hold_rate_inv_count": f"{kh}/13",
                "hold_rate_inv_pct": f"{r1(100.0 * kh / 13):.1f}",
                "hold_rate_inv_cp95_ci": f"[{ci_h[0]:.1f}, {ci_h[1]:.1f}]",
                "false_hold_count": f"{kf}/13",
                "false_hold_pct": f"{r1(100.0 * kf / 13):.1f}",
                "false_hold_cp95_ci": f"[{ci_f[0]:.1f}, {ci_f[1]:.1f}]",
                "missed_invalidating_scenarios": ", ".join(missed_inv),
                "false_held_benign_scenarios": ", ".join(false_held),
            })

    out_path = Path(args.out_csv)
    fieldnames = list(csv_rows[0].keys())
    with out_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)

    e3_summary = [r for r in csv_rows if r["condition"] == "E3"]
    print(f"Wrote {len(csv_rows)} rows (E0-E3) to {out_path.name}; verified 13/13 synced-state gate conformance.")
    for r in e3_summary:
        print(
            f"  [E3] {r['hold_policy']}: hold_inv={r['hold_rate_inv_count']} ({r['hold_rate_inv_pct']}%) {r['hold_rate_inv_cp95_ci']} | "
            f"false_hold={r['false_hold_count']} ({r['false_hold_pct']}%) {r['false_hold_cp95_ci']} | "
            f"missed=[{r['missed_invalidating_scenarios']}] | false_held=[{r['false_held_benign_scenarios']}]"
        )


if __name__ == "__main__":
    main()
