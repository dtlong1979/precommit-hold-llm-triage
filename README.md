# Pre-Commit Holds and LLM Triage in Banking Workflows

Data and code for the paper "Pre-Commit Holds and Large Language Model Triage under Asynchronous Document Lag in Banking Workflows" by Tuan Long Dinh, Huu Thanh Truong and Thi Bich Ngoc Nguyen (AI4SDF 2026).

All banking scenarios are synthetic and in Vietnamese. They contain no personal data or bank files. Specialist raters appear only as V01-V04.

## Files

- `Supplementary_Data_S1.xlsx`: ratings, prompts, all 2,548 model outputs, Tables S1-S6 and test logs. The first sheet describes the others.
- `ABLATION_PROTOCOL.md`: protocol of the 2,132 follow-up runs and the two keyword lists.
- `schemas_38_contracts.json`: contract schemas used by the gate tests.
- `expected_results/`: output of the scripts below, for comparison.

## Running

Python 3.10 or later. No GPU is needed, because the scripts work from the recorded outputs.

```
pip install -r requirements.txt
python reproduce_statistics.py --workbook Supplementary_Data_S1.xlsx
python reproduce_ablations.py --workbook Supplementary_Data_S1.xlsx --out ablation_verified_numbers.json
python routing_per_model.py --workbook Supplementary_Data_S1.xlsx
python operational_tradeoff.py --csv routing_per_model_13pairs.csv
python commit_gate_tests.py
```

- `reproduce_statistics.py`: agreement, baseline results and dependency labels (Sections 3.1, 3.4 and 3.6, Tables 1 and 3).
- `reproduce_ablations.py`: follow-up runs, Qwen3-32B and keyword filters (Section 3.5, Tables 4 and 5).
- `routing_per_model.py`, then `operational_tradeoff.py`: hold rates, loss ratios and projected waits (Sections 4.2 and 4.3, Table 5).
- `commit_gate_tests.py`: the 192 prototype tests (Section 4.1).
