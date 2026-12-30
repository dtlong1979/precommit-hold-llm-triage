# -*- coding: utf-8 -*-
"""
Reproduce Table 5 (operational pre-commit hold trade-off and Config B priority-queue analysis)
from routing_per_model_13pairs.csv (or any expanded CSV with the same columns). Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import json
from math import comb
from pathlib import Path


def clopper_pearson(k: int, n: int, alpha: float = 0.05) -> tuple[float, float]:
    def binom_cdf(x: int, p: float) -> float:
        return sum(comb(n, j) * (p ** j) * ((1.0 - p) ** (n - j)) for j in range(x + 1))

    if k == 0:
        lo = 0.0
    else:
        a, b = 0.0, 1.0
        target = 1.0 - alpha / 2.0
        for _ in range(80):
            mid = 0.5 * (a + b)
            if binom_cdf(k - 1, mid) > target:
                a = mid
            else:
                b = mid
        lo = 0.5 * (a + b)

    if k == n:
        hi = 1.0
    else:
        a, b = 0.0, 1.0
        target = alpha / 2.0
        for _ in range(80):
            mid = 0.5 * (a + b)
            if binom_cdf(k, mid) > target:
                a = mid
            else:
                b = mid
        hi = 0.5 * (a + b)

    return lo, hi


def cobham_wait_reduction_pct(h: float, f: float, q: float, u: float) -> float:
    s1 = q * h + (1.0 - q) * f
    w_ratio = (h * (1.0 - u) + (1.0 - h)) / (1.0 - u * s1)
    return (1.0 - w_ratio) * 100.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="routing_per_model_13pairs.csv", help="Per-model hold table CSV")
    ap.add_argument("--out", default="operational_tradeoff_summary.json", help="Output JSON summary")
    args = ap.parse_args()

    rows = list(csv.DictReader(Path(args.csv).read_text(encoding="utf-8").splitlines()))
    e3_rows = [r for r in rows if r["condition"] == "E3"]

    q_grid = [0.05, 0.10, 0.20, 0.30, 0.50]
    u_grid = [0.50, 0.70, 0.85]

    n_c = int(e3_rows[0]["n_contracts"]) if e3_rows else 13
    lo0, hi0 = clopper_pearson(0, n_c)
    policies = [{
        "id": "no_hold",
        "label": "No pre-gate hold",
        "inv_held": 0,
        "ben_held": 0,
        "n_contracts": n_c,
        "h_point": 0.0,
        "h_ci95": [round(lo0, 4), round(hi0, 4)],
        "f_point": 0.0,
        "f_ci95": [round(lo0, 4), round(hi0, 4)],
        "benign_hold_reduction_vs_configB_pct": 100.0,
        "rho_star_point": {f"q={q:.2f}": round((1 - q) / q, 2) for q in q_grid},
        "rho_star_at_h_lcb95": {f"q={q:.2f}": round((1 - q) / q, 2) for q in q_grid},
    }]

    lo1, hi1 = clopper_pearson(n_c, n_c)
    policies.append({
        "id": "config_b",
        "label": "Config B (hold all arrivals, FIFO)",
        "inv_held": n_c,
        "ben_held": n_c,
        "n_contracts": n_c,
        "h_point": 1.0,
        "h_ci95": [round(lo1, 4), round(hi1, 4)],
        "f_point": 1.0,
        "f_ci95": [round(lo1, 4), round(hi1, 4)],
        "benign_hold_reduction_vs_configB_pct": 0.0,
    })

    order = [
        "Gemma 3 27B IT",
        "Qwen2.5 72B Instruct AWQ",
        "Mistral Small 3.2 24B Instruct",
        "OLMo 2 32B Instruct",
    ]
    by_m = {r["hold_policy"]: r for r in e3_rows}
    for m in order:
        if m not in by_m:
            continue
        r = by_m[m]
        n_i = int(r["n_contracts"])
        kh = int(str(r["hold_rate_inv_count"]).split("/")[0])
        kf = int(str(r["false_hold_count"]).split("/")[0])
        h = kh / n_i
        f = kf / n_i
        h_lo, h_hi = clopper_pearson(kh, n_i)
        f_lo, f_hi = clopper_pearson(kf, n_i)
        rho_pt = {}
        rho_lcb = {}
        for q in q_grid:
            rho_pt[f"q={q:.2f}"] = None if h == 1.0 else round(((1 - q) * (1 - f)) / (q * (1 - h)), 2)
            rho_lcb[f"q={q:.2f}"] = round(((1 - q) * (1 - f)) / (q * (1 - h_lo)), 2)
        pq = {}
        c2_wait = {}
        for u in u_grid:
            for q in (0.10, 0.20):
                pq[f"u={u:.2f},q={q:.2f}"] = round(cobham_wait_reduction_pct(h, f, q, u), 2)
                s1 = q * h + (1.0 - q) * f
                c2_wait[f"u={u:.2f},q={q:.2f}"] = round((1.0 / (1.0 - u * s1) - 1.0) * 100.0, 1)
        policies.append({
            "id": m.lower().split()[0],
            "label": m,
            "inv_held": kh,
            "ben_held": kf,
            "n_contracts": n_i,
            "h_point": round(h, 4),
            "h_ci95": [round(h_lo, 4), round(h_hi, 4)],
            "f_point": round(f, 4),
            "f_ci95": [round(f_lo, 4), round(f_hi, 4)],
            "benign_hold_reduction_vs_configB_pct": round((1.0 - f) * 100.0, 2),
            "rho_star_point": rho_pt,
            "rho_star_at_h_lcb95": rho_lcb,
            "configB_priority_wait_reduction_pct": pq,
            "configB_class2_benign_wait_pct": c2_wait,
        })

    out_obj = {
        "description": f"Operational pre-commit hold trade-off and Config B queue-priority analysis at E3 (n={n_c} contracts)",
        "policies": policies,
    }
    Path(args.out).write_text(json.dumps(out_obj, indent=2), encoding="utf-8")
    print(f"Wrote {args.out} for n={n_c} contracts")


if __name__ == "__main__":
    main()
