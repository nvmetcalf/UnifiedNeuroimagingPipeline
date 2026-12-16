#!/usr/bin/env python3
"""
build_composite_badness.py

Purpose
-------
Merge one or more per-frame TSV files and compute a composite badness score
from selected framewise metrics.

This script is intended as the second step in a modular frame-censoring
workflow:

1. compute_dvars.py
   Computes dvars and std_dvars from a 4D NIfTI.

2. build_composite_badness.py
   Merges dvars with other framewise metrics and computes a composite badness
   score.

3. optimize_censor_threshold.py
   Sweeps thresholds on the composite badness score, selects a threshold using
   one of several robust methods, and writes a 1-or-0 censor vector.

Inputs
------
One or more TSV files containing a shared column:
- frame_index

Examples of useful columns include:
- dvars
- std_dvars
- brain_rms_fd_mm
- brain_mean_fd_mm
- brain_median_fd_mm
- brain_p95_fd_mm
- brain_max_fd_mm
- power_fd_mm
- any other per-frame metric where higher values indicate worse frame quality

Outputs
-------
1. A TSV containing:
   - frame_index
   - raw included metrics
   - scaled badness versions of those metrics
   - n_metrics_present
   - composite_badness

2. An optional human-readable report describing:
   - input files
   - included metrics
   - weighting
   - normalization
   - missing-data handling
   - summary statistics
   - interpretation guidance
   - citations

Composite badness definition
----------------------------
Each selected metric is transformed into a scaled badness component.

By default this script assumes:
- larger metric values mean worse frame quality

For each metric x, the script computes a robust scaled version:

    z = [ x - median x ] / IQR x

Then shifts the finite values so the minimum becomes 0:

    scaled_badness = z - min z

This preserves ordering, uses robust centering and scaling, and ensures that
all scaled badness components are nonnegative.

The final composite badness score is the weighted mean across available
scaled metrics for each frame:

    composite_badness[t] =
        sum over metrics of weight[m] * scaled_badness[m, t]
        ----------------------------------------------------
          sum over available metric weights at frame t

Interpretation
--------------
Higher composite_badness means a frame looks worse according to the selected
metrics and weights.

This score is not a probability and does not by itself define a universal
good or bad frame. It is a ranking-oriented summary designed for threshold
selection in the next workflow step.

Handling of missing values
--------------------------
If a selected metric is missing or non-finite for a frame, that metric is
excluded from the weighted mean for that frame.

The output column n_metrics_present records how many selected metrics were
finite for each frame.

Limitations
-----------
- The composite score depends on the selected metrics.
- The composite score depends on the chosen weights.
- The composite score depends on robust scaling within the current run.
- Different studies may justify different metric sets and weights.
- This script assumes larger values mean worse quality for selected metrics.

Expected downstream usage
-------------------------
The output TSV from this script is intended to be used by:
- optimize_censor_threshold.py

Citations
---------
Motion and framewise displacement context:
- Power JD, Barnes KA, Snyder AZ, Schlaggar BL, Petersen SE. Spurious but
  systematic correlations in functional connectivity MRI networks arise from
  subject motion. NeuroImage. 2012;59(3):2142-2154.

- Friston KJ, Williams S, Howard R, Frackowiak RSJ, Turner R. Movement-related
  effects in fMRI time-series. Magn Reson Med. 1996;35(3):346-355.

- Jenkinson M, Bannister P, Brady M, Smith S. Improved optimization for the
  robust and accurate linear registration and motion correction of brain images.
  NeuroImage. 2002;17(2):825-841.

DVARS and QC context:
- Smyser CD, Snyder AZ, Neil JJ. Functional connectivity MRI in infants:
  exploration of the functional organization of the developing brain.
  NeuroImage. 2011;56(3):1437-1452.

- Afyouni S, Nichols TE. Insight and inference for DVARS.
  NeuroImage. 2018;172:291-312.

- Nichols TE, Das S, Eickhoff SB, et al. Best practices in data analysis and
  sharing in neuroimaging using MRI. Nat Neurosci. 2017;20(3):299-303.
"""

import argparse
import os
import sys
from typing import Dict, List, Optional

import numpy as np
import pandas as pd


def build_usage_text() -> str:
    """
    Return a detailed usage/help message.

    This is shown when the script is run with no arguments and serves as a
    self-contained explanation of required inputs, outputs, methods, and how
    this script connects to the previous and next steps in the workflow.
    """
    return """
build_composite_badness.py

Purpose
-------
Merge one or more per-frame TSV files and compute a composite badness score
from selected framewise metrics.

This script is intended as the second step in a modular frame-censoring
workflow:

1. compute_dvars.py
   Computes dvars and std_dvars from a 4D NIfTI.

2. build_composite_badness.py
   Merges dvars with other framewise metrics and computes a composite badness
   score.

3. optimize_censor_threshold.py
   Sweeps thresholds on the composite badness score, selects a threshold using
   one of several robust methods, and writes a 1-or-0 censor vector.

Inputs
------
One or more TSV files containing a shared column:
- frame_index

Examples of useful columns include:
- dvars
- std_dvars
- brain_rms_fd_mm
- brain_mean_fd_mm
- brain_median_fd_mm
- brain_p95_fd_mm
- brain_max_fd_mm
- power_fd_mm
- any other per-frame metric where higher values indicate worse frame quality

Required inputs
---------------
--input-tsvs
  Comma-separated list of one or more TSV files to merge on frame_index.

--metric-cols
  Comma-separated list of metric columns to include in the composite score.

--out-tsv
  Output TSV containing merged metrics, scaled badness components, and the
  final composite badness score.

Optional inputs
---------------
--metric-weights
  Comma-separated weights matching --metric-cols.
  If omitted, all selected metrics receive weight 1.0.

--report-out
  Optional human-readable text report.

--merge-how
  Merge behavior across input TSVs.
  Choices:
  - inner
  - outer

  inner:
    Keep only frame_index values present in all input TSVs.

  outer:
    Keep the union of frame_index values across TSVs.

  Default: inner

--allow-duplicate-metric-cols
  By default, if the same non-key column appears in more than one input TSV,
  the script raises an error. This flag allows duplicate columns only if they
  are numerically identical after merging.

How metrics are interpreted
---------------------------
This script assumes that larger values mean worse frame quality for all
selected metrics.

Examples of compatible metrics:
- dvars
- std_dvars
- brain_rms_fd_mm
- brain_mean_fd_mm
- brain_median_fd_mm
- brain_p95_fd_mm
- brain_max_fd_mm
- power_fd_mm

Columns that are not valid metric inputs
----------------------------------------
The following kinds of columns should not be supplied in --metric-cols:
- frame_index
- valid_for_diff
- n_metrics_present
- composite_badness
- any column ending in _scaled_badness

These are bookkeeping or derived columns rather than raw framewise metrics.

Composite badness definition
----------------------------
Each selected metric is transformed into a scaled badness component.

By default this script assumes:
- larger metric values mean worse frame quality

For each metric x, the script computes a robust scaled version:

    z = [ x - median x ] / IQR x

Then shifts the finite values so the minimum becomes 0:

    scaled_badness = z - min z

This preserves ordering, uses robust centering and scaling, and ensures that
all scaled badness components are nonnegative.

If IQR is zero or non-finite for a metric, the script falls back to:

    scaled_badness = [ x - median x ] - min [ x - median x ]

This preserves ordering while avoiding division by zero.

How the composite score is computed
-----------------------------------
The final composite badness score is the weighted mean across available
scaled metrics for each frame:

    composite_badness[t] =
        sum over metrics of weight[m] * scaled_badness[m, t]
        ----------------------------------------------------
          sum over available metric weights at frame t

Interpretation
--------------
Higher composite_badness means a frame looks worse according to the selected
metrics and weights.

This score is not a probability and does not by itself define a universal
good or bad frame. It is a ranking-oriented summary designed for threshold
selection in the next workflow step.

Handling of missing values
--------------------------
If a selected metric is missing or non-finite for a frame, that metric is
excluded from the weighted mean for that frame.

The output column n_metrics_present records how many selected metrics were
finite for each frame.

If all selected metrics are missing for a frame, composite_badness is NaN for
that frame.

Metric weights
--------------
Weights must:
- match the number of selected metric columns
- be nonnegative
- include at least one positive value

Larger weights give a metric more influence in the final composite score.

Output TSV columns
------------------
frame_index
  Zero-based frame number.

<metric>
  Original raw metric columns from the merged inputs.

<metric>_scaled_badness
  Robustly normalized nonnegative badness version of each selected metric.

n_metrics_present
  Number of selected metrics with finite values for that frame.

composite_badness
  Final weighted mean badness score.

Limitations
-----------
- The composite score depends on the selected metrics.
- The composite score depends on the chosen weights.
- The composite score depends on robust scaling within the current run.
- Different studies may justify different metric sets and weights.
- This script assumes larger values mean worse quality for selected metrics.

Examples
--------
1. Combine DVARS with FD metrics:

python build_composite_badness.py \\
  --input-tsvs dvars.tsv,fd_metrics.tsv \\
  --metric-cols dvars,std_dvars,brain_rms_fd_mm,power_fd_mm \\
  --metric-weights 1.0,0.5,1.0,0.5 \\
  --out-tsv composite_badness.tsv \\
  --report-out composite_report.txt

2. Use only DVARS-derived metrics:

python build_composite_badness.py \\
  --input-tsvs dvars.tsv \\
  --metric-cols dvars,std_dvars \\
  --metric-weights 1.0,0.5 \\
  --out-tsv composite_badness.tsv \\
  --report-out composite_report.txt

3. Merge using outer join:

python build_composite_badness.py \\
  --input-tsvs dvars.tsv,fd_metrics.tsv \\
  --metric-cols dvars,brain_rms_fd_mm \\
  --merge-how outer \\
  --out-tsv composite_badness.tsv

What the next script needs
--------------------------
The next script, optimize_censor_threshold.py, will use the TSV from this
script. It expects:
- frame_index
- composite_badness

It can also use:
- dvars
- std_dvars
- valid_for_diff
- other raw metric columns for plotting and interpretation

Citations
---------
Motion and framewise displacement context:
- Power JD, Barnes KA, Snyder AZ, Schlaggar BL, Petersen SE. Spurious but
  systematic correlations in functional connectivity MRI networks arise from
  subject motion. NeuroImage. 2012;59(3):2142-2154.

- Friston KJ, Williams S, Howard R, Frackowiak RSJ, Turner R. Movement-related
  effects in fMRI time-series. Magn Reson Med. 1996;35(3):346-355.

- Jenkinson M, Bannister P, Brady M, Smith S. Improved optimization for the
  robust and accurate linear registration and motion correction of brain images.
  NeuroImage. 2002;17(2):825-841.

DVARS and QC context:
- Smyser CD, Snyder AZ, Neil JJ. Functional connectivity MRI in infants:
  exploration of the functional organization of the developing brain.
  NeuroImage. 2011;56(3):1437-1452.

- Afyouni S, Nichols TE. Insight and inference for DVARS.
  NeuroImage. 2018;172:291-312.

- Nichols TE, Das S, Eickhoff SB, et al. Best practices in data analysis and
  sharing in neuroimaging using MRI. Nat Neurosci. 2017;20(3):299-303.
""".strip()


def parse_args():
    """
    Parse command-line arguments.

    If the script is run without arguments, print the detailed usage text and
    exit cleanly.
    """
    if len(sys.argv) == 1:
        print(build_usage_text())
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="Merge per-frame TSV files and compute a composite badness score."
    )
    parser.add_argument("--input-tsvs", required=True, help="Comma-separated list of input TSV files.")
    parser.add_argument("--metric-cols", required=True, help="Comma-separated list of metric columns.")
    parser.add_argument("--out-tsv", required=True, help="Output TSV.")
    parser.add_argument("--metric-weights", default=None, help="Comma-separated weights matching --metric-cols.")
    parser.add_argument("--report-out", default=None, help="Optional human-readable text report.")
    parser.add_argument("--merge-how", choices=["inner", "outer"], default="inner", help="Merge behavior on frame_index.")
    parser.add_argument(
        "--allow-duplicate-metric-cols",
        action="store_true",
        help="Allow duplicate non-key columns only if numerically identical after merging."
    )
    return parser.parse_args()


def parse_csv_list(text: Optional[str], cast_type=str) -> List:
    if text is None:
        return []
    return [cast_type(x.strip()) for x in text.split(",") if x.strip() != ""]


def load_tsv_checked(path: str) -> pd.DataFrame:
    if not os.path.exists(path):
        raise ValueError(f"Input TSV does not exist: {path}")

    try:
        df = pd.read_csv(path, sep="\t")
    except Exception as exc:
        raise ValueError(f"Could not read TSV file: {path}\n{exc}")

    if "frame_index" not in df.columns:
        raise ValueError(f"Input TSV is missing required column 'frame_index': {path}")

    df["frame_index"] = pd.to_numeric(df["frame_index"], errors="raise").astype(int)

    if df["frame_index"].duplicated().any():
        dupes = df.loc[df["frame_index"].duplicated(), "frame_index"].tolist()
        raise ValueError(
            f"Input TSV contains duplicate frame_index values: {path}\n"
            f"Examples: {dupes[:10]}"
        )

    df = df.sort_values("frame_index").reset_index(drop=True)
    return df


def validate_metric_columns_exist(df: pd.DataFrame, metric_cols: List[str]) -> None:
    missing = [c for c in metric_cols if c not in df.columns]
    if missing:
        raise ValueError(f"The following requested metric columns were not found in the merged table: {missing}")


def validate_metric_columns_allowed(metric_cols: List[str]) -> None:
    forbidden = {"frame_index", "valid_for_diff", "n_metrics_present", "composite_badness"}
    bad = [c for c in metric_cols if c in forbidden or c.endswith("_scaled_badness")]
    if bad:
        raise ValueError(f"These columns cannot be used as metric-cols: {bad}")


def coerce_metrics_to_numeric(df: pd.DataFrame, metric_cols: List[str]) -> pd.DataFrame:
    out = df.copy()
    for col in metric_cols:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    return out


def robust_nonnegative_scale(values: np.ndarray) -> np.ndarray:
    out = np.full(values.shape, np.nan, dtype=float)
    finite = np.isfinite(values)

    if np.sum(finite) == 0:
        return out

    v = values[finite]
    med = np.median(v)
    q25 = np.percentile(v, 25)
    q75 = np.percentile(v, 75)
    iqr = q75 - q25

    if not np.isfinite(iqr) or iqr == 0:
        scaled = v - med
    else:
        scaled = (v - med) / iqr

    scaled = scaled - np.min(scaled)
    out[finite] = scaled
    return out


def summarize_vector(values: np.ndarray) -> dict:
    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return {
            "n_finite": 0,
            "mean": np.nan,
            "std": np.nan,
            "median": np.nan,
            "min": np.nan,
            "max": np.nan,
            "p05": np.nan,
            "p25": np.nan,
            "p75": np.nan,
            "p95": np.nan,
        }

    return {
        "n_finite": int(finite.size),
        "mean": float(np.mean(finite)),
        "std": float(np.std(finite, ddof=0)),
        "median": float(np.median(finite)),
        "min": float(np.min(finite)),
        "max": float(np.max(finite)),
        "p05": float(np.percentile(finite, 5)),
        "p25": float(np.percentile(finite, 25)),
        "p75": float(np.percentile(finite, 75)),
        "p95": float(np.percentile(finite, 95)),
    }


def merge_input_tables(
    paths: List[str],
    merge_how: str,
    allow_duplicate_metric_cols: bool,
) -> pd.DataFrame:
    if len(paths) == 0:
        raise ValueError("No input TSV files were provided.")

    merged = load_tsv_checked(paths[0]).copy()

    for path in paths[1:]:
        next_df = load_tsv_checked(path).copy()

        overlapping_nonkey = sorted(
            set(merged.columns).intersection(set(next_df.columns)) - {"frame_index"}
        )

        if overlapping_nonkey and not allow_duplicate_metric_cols:
            raise ValueError(
                "Duplicate non-key columns detected across input TSVs. "
                "Either remove duplicates upstream or use "
                "--allow-duplicate-metric-cols if they are expected to be identical.\n"
                f"Duplicate columns: {overlapping_nonkey}"
            )

        if overlapping_nonkey and allow_duplicate_metric_cols:
            temp = pd.merge(
                merged,
                next_df,
                on="frame_index",
                how=merge_how,
                suffixes=("_leftdup", "_rightdup"),
            )

            for col in overlapping_nonkey:
                left_col = f"{col}_leftdup"
                right_col = f"{col}_rightdup"

                left_vals = pd.to_numeric(temp[left_col], errors="coerce").to_numpy(dtype=float)
                right_vals = pd.to_numeric(temp[right_col], errors="coerce").to_numpy(dtype=float)

                equal_mask = (
                    (np.isnan(left_vals) & np.isnan(right_vals)) |
                    np.isclose(left_vals, right_vals, equal_nan=True)
                )

                if not np.all(equal_mask):
                    raise ValueError(
                        "Duplicate column values were not identical after merge "
                        f"for column '{col}' while using --allow-duplicate-metric-cols."
                    )

                temp[col] = temp[left_col]
                temp = temp.drop(columns=[left_col, right_col])

            merged = temp
        else:
            merged = pd.merge(merged, next_df, on="frame_index", how=merge_how)

    merged = merged.sort_values("frame_index").reset_index(drop=True)
    return merged


def build_composite_badness(
    df: pd.DataFrame,
    metric_cols: List[str],
    metric_weights: Dict[str, float],
) -> pd.DataFrame:
    out = df.copy()

    weighted_sum = np.zeros(out.shape[0], dtype=float)
    weight_sum = np.zeros(out.shape[0], dtype=float)
    n_present = np.zeros(out.shape[0], dtype=int)

    for metric in metric_cols:
        raw_values = out[metric].to_numpy(dtype=float)
        scaled = robust_nonnegative_scale(raw_values)
        out[f"{metric}_scaled_badness"] = scaled

        w = float(metric_weights[metric])
        finite = np.isfinite(scaled)

        weighted_sum[finite] += w * scaled[finite]
        weight_sum[finite] += w
        n_present[finite] += 1

    composite = np.full(out.shape[0], np.nan, dtype=float)
    valid = weight_sum > 0
    composite[valid] = weighted_sum[valid] / weight_sum[valid]

    out["n_metrics_present"] = n_present
    out["composite_badness"] = composite
    return out


def write_report(
    path: str,
    input_paths: List[str],
    merge_how: str,
    metric_cols: List[str],
    metric_weights: Dict[str, float],
    out_df: pd.DataFrame,
) -> None:
    lines = []
    lines.append("Composite Badness Construction Report")
    lines.append("=" * 80)
    lines.append("")
    lines.append("Purpose")
    lines.append("-" * 80)
    lines.append(
        "This report summarizes construction of a composite framewise badness "
        "score from one or more per-frame TSV files. The resulting output is "
        "intended for downstream threshold optimization and censor-vector generation."
    )
    lines.append("")
    lines.append("Inputs")
    lines.append("-" * 80)
    for p in input_paths:
        lines.append(f"  - {p}")
    lines.append(f"Merge strategy: {merge_how}")
    lines.append("")
    lines.append("Selected metrics and weights")
    lines.append("-" * 80)
    for metric in metric_cols:
        lines.append(f"  - {metric}: weight = {metric_weights[metric]}")
    lines.append("")
    lines.append("Method")
    lines.append("-" * 80)
    lines.append(
        "Each selected metric was robustly centered using its median and scaled "
        "using its interquartile range. The scaled values were then shifted so "
        "that the minimum finite value became 0, producing a nonnegative badness "
        "component for each metric."
    )
    lines.append("")
    lines.append(
        "The final composite_badness score was computed as the weighted mean of "
        "available scaled badness components at each frame. If a selected metric "
        "was missing or non-finite for a frame, that metric was excluded from the "
        "weighted mean for that frame."
    )
    lines.append("")
    lines.append("Composite summary statistics")
    lines.append("-" * 80)
    comp_stats = summarize_vector(out_df["composite_badness"].to_numpy(dtype=float))
    for key in ["n_finite", "mean", "std", "median", "min", "max", "p05", "p25", "p75", "p95"]:
        lines.append(f"{key:>10}: {comp_stats[key]}")
    lines.append("")
    lines.append("Interpretation")
    lines.append("-" * 80)
    lines.append(
        "Higher composite_badness indicates a frame appears worse according to "
        "the selected metrics and weights. This score is intended to support "
        "threshold selection rather than serve as a universal probability of artifact."
    )
    lines.append("")
    lines.append("Expected downstream usage")
    lines.append("-" * 80)
    lines.append(
        "The output TSV from this script is intended to be used by "
        "optimize_censor_threshold.py, which will sweep thresholds on "
        "composite_badness and write a one-row tab-separated censor vector."
    )
    lines.append("")
    lines.append("Citations")
    lines.append("-" * 80)
    lines.append(
        "Power JD, Barnes KA, Snyder AZ, Schlaggar BL, Petersen SE. Spurious but "
        "systematic correlations in functional connectivity MRI networks arise "
        "from subject motion. NeuroImage. 2012;59(3):2142-2154."
    )
    lines.append(
        "Friston KJ, Williams S, Howard R, Frackowiak RSJ, Turner R. "
        "Movement-related effects in fMRI time-series. Magn Reson Med. "
        "1996;35(3):346-355."
    )
    lines.append(
        "Jenkinson M, Bannister P, Brady M, Smith S. Improved optimization for "
        "the robust and accurate linear registration and motion correction of "
        "brain images. NeuroImage. 2002;17(2):825-841."
    )
    lines.append(
        "Smyser CD, Snyder AZ, Neil JJ. Functional connectivity MRI in infants: "
        "exploration of the functional organization of the developing brain. "
        "NeuroImage. 2011;56(3):1437-1452."
    )
    lines.append(
        "Afyouni S, Nichols TE. Insight and inference for DVARS. "
        "NeuroImage. 2018;172:291-312."
    )
    lines.append(
        "Nichols TE, Das S, Eickhoff SB, et al. Best practices in data analysis "
        "and sharing in neuroimaging using MRI. Nat Neurosci. 2017;20(3):299-303."
    )

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        f.write("\n")


def main():
    args = parse_args()

    input_paths = parse_csv_list(args.input_tsvs, str)
    metric_cols = parse_csv_list(args.metric_cols, str)
    metric_weights_list = parse_csv_list(args.metric_weights, float)

    if len(input_paths) == 0:
        raise ValueError("At least one input TSV must be provided via --input-tsvs.")

    if len(metric_cols) == 0:
        raise ValueError("At least one metric column must be provided via --metric-cols.")

    validate_metric_columns_allowed(metric_cols)

    if args.metric_weights is None:
        metric_weights = {metric: 1.0 for metric in metric_cols}
    else:
        if len(metric_weights_list) != len(metric_cols):
            raise ValueError("--metric-weights must have the same number of entries as --metric-cols.")
        metric_weights = {
            metric: float(weight)
            for metric, weight in zip(metric_cols, metric_weights_list)
        }

    for metric, weight in metric_weights.items():
        if weight < 0:
            raise ValueError(f"Metric weight must be nonnegative for {metric}: {weight}")

    if not any(weight > 0 for weight in metric_weights.values()):
        raise ValueError("At least one metric weight must be positive.")

    merged_df = merge_input_tables(
        paths=input_paths,
        merge_how=args.merge_how,
        allow_duplicate_metric_cols=args.allow_duplicate_metric_cols,
    )

    validate_metric_columns_exist(merged_df, metric_cols)
    merged_df = coerce_metrics_to_numeric(merged_df, metric_cols)

    out_df = build_composite_badness(
        df=merged_df,
        metric_cols=metric_cols,
        metric_weights=metric_weights,
    )

    out_df.to_csv(args.out_tsv, sep="\t", index=False)

    if args.report_out is not None:
        write_report(
            path=args.report_out,
            input_paths=input_paths,
            merge_how=args.merge_how,
            metric_cols=metric_cols,
            metric_weights=metric_weights,
            out_df=out_df,
        )

    print(f"Wrote composite badness TSV: {args.out_tsv}")
    if args.report_out is not None:
        print(f"Wrote report: {args.report_out}")
    print(f"Rows written: {out_df.shape[0]}")
    print("Selected metrics:")
    for metric in metric_cols:
        print(f"  - {metric}  weight={metric_weights[metric]}")


if __name__ == "__main__":
    main()
