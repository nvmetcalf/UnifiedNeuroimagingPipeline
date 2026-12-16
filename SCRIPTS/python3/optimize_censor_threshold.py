#!/usr/bin/env python3
"""
optimize_censor_threshold.py

Purpose
-------
Optimize a frame-censoring threshold from a per-frame composite badness score.

This script is intended as the third step in a modular frame-censoring
workflow:

1. compute_dvars.py
   Computes dvars and std_dvars from a 4D NIfTI and writes a per-frame TSV.

2. build_composite_badness.py
   Merges one or more per-frame TSV files and computes composite_badness.

3. optimize_censor_threshold.py
   Sweeps thresholds on composite_badness, evaluates retention-quality
   tradeoffs, selects a threshold using one of several methods, writes a
   1-or-0 censor vector, and generates diagnostic figures.

Core idea
---------
A higher composite_badness indicates a worse frame.

For a tested threshold T:
- keep frame if composite_badness <= T
- censor frame if composite_badness > T

Optional padding expands censoring around bad frames.
Optional minimum-segment enforcement removes very short retained segments.

Inputs
------
Required input TSV:
- frame_index
- composite_badness

Strongly recommended columns:
- dvars
- std_dvars
- valid_for_diff

Optional additional numeric columns:
- any raw framewise metric you want shown in the framewise plot

Outputs
-------
1. Censor vector:
   - one row
   - tab-separated
   - no header
   - 1 = keep
   - 0 = censor

2. Threshold summary TSV:
   - one row per tested threshold
   - retention, censoring, continuity, quality, utility, and selection fields

3. Human-readable report:
   - threshold sweep settings
   - threshold-selection method
   - selected threshold
   - retained and censored fractions
   - continuity and fragmentation metrics
   - quality metrics
   - interpretation guidance

4. Framewise diagnostics figure:
   - raw framewise metrics
   - scaled badness components
   - composite badness
   - selected threshold
   - final keep-censor strip

5. Threshold diagnostics figure:
   - retention and censoring curves
   - quality-improvement curves
   - continuity and fragmentation curves
   - utility curve
   - elbow or Pareto diagnostics where relevant

Threshold-selection methods
---------------------------
utility_max
  Select the threshold with the maximum utility score.

constrained_utility
  Select the highest-utility threshold among those satisfying practical
  constraints such as minimum retained fraction and minimum segment length.

elbow_utility
  Select the elbow of the utility-vs-threshold curve.

elbow_retention_quality
  Select the elbow of a composite retained-data quality-vs-retention curve.

pareto
  Select from the Pareto-efficient set using multiple objectives, then break
  ties by utility score.

percentile_target
  Select the threshold closest to a requested retained or censored fraction.

Quality metrics used during threshold evaluation
------------------------------------------------
Depending on available columns, the script can evaluate:
- retained_fraction
- censored_fraction
- mean DVARS among valid diff frames
- mean standardized DVARS among valid diff frames
- reduction in DVARS after censoring
- reduction in standardized DVARS after censoring
- reduction in absolute correlation between composite_badness and DVARS
- number of retained segments
- median retained segment length
- mean retained segment length

Interpretation
--------------
This script does not claim a universal censoring threshold. Instead, it helps
identify a threshold that balances:
- retaining enough data
- reducing likely artifact burden
- avoiding excessive fragmentation
- preserving usable contiguous segments

The selected threshold depends on:
- the metrics used to construct composite_badness
- the threshold range tested
- padding settings
- minimum-segment rules
- utility weights
- the threshold-selection method

Handling of valid_for_diff
--------------------------
DVARS and standardized DVARS are difference-based measures, so the first frame
or other frames may be marked invalid for difference-based interpretation.

When present:
- valid_for_diff == 1 frames are used for DVARS-based summary statistics
- valid_for_diff == 1 frames are used for badness-DVARS correlations

For plotting raw framewise metrics, valid_for_diff is treated as bookkeeping
and is not shown as a raw metric trace.

Limitations
-----------
- Threshold optimization depends on the tested threshold range.
- Utility-based selection depends on chosen weights.
- Elbow detection is heuristic rather than inferential.
- Pareto selection depends on the chosen objective set.
- Retention and artifact reduction can trade off against each other.
- Different datasets may justify different constraints and defaults.

Expected upstream usage
-----------------------
This script expects output from:
- build_composite_badness.py

That upstream TSV should contain:
- frame_index
- composite_badness

It is strongly recommended that it also contain:
- dvars
- std_dvars
- valid_for_diff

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
from typing import Dict, List, Tuple

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def build_usage_text() -> str:
    """
    Return detailed usage/help text.
    """
    return """
optimize_censor_threshold.py

Purpose
-------
Optimize a censoring threshold from a per-frame composite badness score.

This is the third step in the modular workflow:

1. compute_dvars.py
   Produces dvars.tsv

2. build_composite_badness.py
   Produces composite_badness.tsv

3. optimize_censor_threshold.py
   Sweeps thresholds on composite_badness, chooses a threshold using one of
   several robust methods, writes a 1-or-0 censor vector, and generates
   diagnostic figures including elbow visualization.

Required input
--------------
--composite-tsv
  TSV produced by build_composite_badness.py.

Required outputs
----------------
--censor-out
  Output one-row tab-separated censor vector with no header.
  1 = keep, 0 = censor

--summary-out
  Output TSV with one row per tested threshold.

--report-out
  Output human-readable text report.

--framewise-figure-out
  Output PNG showing framewise metrics, badness, and keep-censor decisions.

--threshold-figure-out
  Output PNG showing threshold sweep curves and elbow diagnostics.

Required columns in composite TSV
---------------------------------
- frame_index
- composite_badness

Strongly recommended columns
----------------------------
- dvars
- std_dvars
- valid_for_diff

Optional additional columns
---------------------------
Any additional numeric columns may be carried through and shown in the raw
framewise plot for interpretation.

Threshold sweep options
-----------------------
--threshold-min
  Minimum threshold to test.
  Default: 5th percentile of finite composite_badness

--threshold-max
  Maximum threshold to test.
  Default: 95th percentile of finite composite_badness

--n-thresholds
  Number of thresholds to test.
  Default: 60

Censor-expansion options
------------------------
--backward-pad
  Number of preceding frames to censor around each bad frame.
  Default: 0

--forward-pad
  Number of following frames to censor around each bad frame.
  Default: 0

--min-segment-length
  Minimum retained contiguous segment length.
  Retained segments shorter than this are removed.
  Default: 1

Threshold-selection methods
---------------------------
--selection-method utility_max
  Choose threshold with highest utility score.

--selection-method constrained_utility
  Choose highest-utility threshold satisfying constraints.

--selection-method elbow_utility
  Choose elbow of utility-vs-threshold curve.

--selection-method elbow_retention_quality
  Choose elbow of a composite retained-data quality-vs-retention curve.

--selection-method pareto
  Choose from Pareto-efficient set, then tie-break by utility.

--selection-method percentile_target
  Choose threshold closest to target retained or censored fraction.

Constraint options
------------------
--min-retained-fraction
  Minimum acceptable retained fraction.
  Default: 0.2

--min-median-segment-length
  Minimum acceptable median retained segment length.
  Default: 1

--max-n-segments
  Optional maximum acceptable number of retained segments.

Percentile-target options
-------------------------
--target-retained-fraction
  Used only with percentile_target.
  Must be between 0 and 1.

--target-censored-fraction
  Used only with percentile_target.
  Must be between 0 and 1.

Exactly one of these may be supplied when using percentile_target.

Utility-score weights
---------------------
These weights affect threshold selection, not frame badness construction.

--weight-retention
  Weight on retained_fraction

--weight-dvars-reduction
  Weight on dvars_reduction_fraction

--weight-std-dvars-reduction
  Weight on std_dvars_reduction_fraction

--weight-corr-reduction
  Weight on badness-DVARS correlation reduction

--weight-segment-length
  Weight on median retained segment length

--weight-fragmentation
  Weight favoring lower fragmentation, operationalized as fewer segments

Utility penalty option
----------------------
--retention-penalty
  Penalty subtracted from utility when retained_fraction is below
  --min-retained-fraction.

How threshold evaluation works
------------------------------
For each tested threshold T:
- keep frame if composite_badness <= T
- censor frame if composite_badness > T
- expand censoring by backward and forward padding if requested
- remove retained segments shorter than --min-segment-length
- compute retention, continuity, fragmentation, and quality summaries

How quality summaries are computed
----------------------------------
If dvars and std_dvars are present, the script evaluates:
- mean DVARS over all valid diff frames
- mean DVARS over retained valid diff frames
- DVARS reduction fraction
- mean standardized DVARS over all valid diff frames
- mean standardized DVARS over retained valid diff frames
- standardized DVARS reduction fraction

If valid_for_diff is present:
- only valid_for_diff == 1 frames are used for DVARS-based summaries
- only valid_for_diff == 1 frames are used for badness-DVARS correlations

Utility score concept
---------------------
The utility score combines normalized versions of:
- retained fraction
- DVARS reduction
- standardized DVARS reduction
- badness-DVARS correlation reduction
- retained segment length
- lower fragmentation

This is a practical ranking score for threshold selection rather than a
statistical test.

Elbow methods
-------------
elbow_utility:
  Detects the point of maximum perpendicular distance from the utility curve
  to the line joining the first and last finite points.

elbow_retention_quality:
  Builds a composite retained-data quality score and detects the elbow in
  quality-vs-retention space.

Pareto method
-------------
The Pareto method considers multiple objectives jointly:
- maximize retained_fraction
- maximize retention_quality_score
- maximize badness_dvars_corr_reduction
- minimize n_segments
- maximize median_segment_length

It then selects from the Pareto-efficient set and breaks ties using utility.

Interpretation
--------------
The selected threshold is a data-dependent compromise between retaining enough
data and reducing likely artifact burden. It should be reviewed alongside the
diagnostic figures and the threshold summary table.

Censor vector format
--------------------
The censor vector is written as:
- one row
- tab-separated
- no header
- 1 means keep
- 0 means censor

Examples
--------
1. Constrained utility selection:

python optimize_censor_threshold.py \\
  --composite-tsv composite_badness.tsv \\
  --censor-out censor_vector.tsv \\
  --summary-out threshold_summary.tsv \\
  --report-out threshold_report.txt \\
  --framewise-figure-out framewise.png \\
  --threshold-figure-out thresholds.png \\
  --selection-method constrained_utility \\
  --min-retained-fraction 0.25 \\
  --min-median-segment-length 5 \\
  --backward-pad 1 \\
  --forward-pad 2 \\
  --min-segment-length 3

2. Elbow on utility curve:

python optimize_censor_threshold.py \\
  --composite-tsv composite_badness.tsv \\
  --censor-out censor_vector.tsv \\
  --summary-out threshold_summary.tsv \\
  --report-out threshold_report.txt \\
  --framewise-figure-out framewise.png \\
  --threshold-figure-out thresholds.png \\
  --selection-method elbow_utility

3. Match a target retained fraction:

python optimize_censor_threshold.py \\
  --composite-tsv composite_badness.tsv \\
  --censor-out censor_vector.tsv \\
  --summary-out threshold_summary.tsv \\
  --report-out threshold_report.txt \\
  --framewise-figure-out framewise.png \\
  --threshold-figure-out thresholds.png \\
  --selection-method percentile_target \\
  --target-retained-fraction 0.60

4. Pareto-based selection:

python optimize_censor_threshold.py \\
  --composite-tsv composite_badness.tsv \\
  --censor-out censor_vector.tsv \\
  --summary-out threshold_summary.tsv \\
  --report-out threshold_report.txt \\
  --framewise-figure-out framewise.png \\
  --threshold-figure-out thresholds.png \\
  --selection-method pareto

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
        description=(
            "Optimize a censor threshold from composite_badness and generate "
            "diagnostic figures including elbow visualization."
        )
    )

    parser.add_argument("--composite-tsv", required=True, help="Input TSV from build_composite_badness.py")
    parser.add_argument("--censor-out", required=True, help="Output one-row tab-separated censor vector with no header")
    parser.add_argument("--summary-out", required=True, help="Output TSV with threshold sweep summary")
    parser.add_argument("--report-out", required=True, help="Output human-readable text report")
    parser.add_argument("--framewise-figure-out", required=True, help="Output PNG for framewise diagnostics")
    parser.add_argument("--threshold-figure-out", required=True, help="Output PNG for threshold sweep and elbow diagnostics")

    parser.add_argument("--threshold-min", type=float, default=None, help="Minimum threshold to test")
    parser.add_argument("--threshold-max", type=float, default=None, help="Maximum threshold to test")
    parser.add_argument("--n-thresholds", type=int, default=60, help="Number of thresholds to test")

    parser.add_argument("--backward-pad", type=int, default=0, help="Frames before each bad frame to censor")
    parser.add_argument("--forward-pad", type=int, default=0, help="Frames after each bad frame to censor")
    parser.add_argument("--min-segment-length", type=int, default=1, help="Minimum retained contiguous segment length")

    parser.add_argument(
        "--selection-method",
        choices=[
            "utility_max",
            "constrained_utility",
            "elbow_utility",
            "elbow_retention_quality",
            "pareto",
            "percentile_target",
        ],
        default="constrained_utility",
        help="Threshold-selection method"
    )

    parser.add_argument("--min-retained-fraction", type=float, default=0.2, help="Minimum acceptable retained fraction")
    parser.add_argument("--min-median-segment-length", type=float, default=1.0, help="Minimum acceptable median retained segment length")
    parser.add_argument("--max-n-segments", type=int, default=None, help="Optional maximum acceptable number of retained segments")

    parser.add_argument("--target-retained-fraction", type=float, default=None, help="Target retained fraction for percentile_target")
    parser.add_argument("--target-censored-fraction", type=float, default=None, help="Target censored fraction for percentile_target")

    parser.add_argument("--weight-retention", type=float, default=1.0, help="Utility weight for retention")
    parser.add_argument("--weight-dvars-reduction", type=float, default=1.0, help="Utility weight for DVARS reduction")
    parser.add_argument("--weight-std-dvars-reduction", type=float, default=0.5, help="Utility weight for standardized DVARS reduction")
    parser.add_argument("--weight-corr-reduction", type=float, default=1.0, help="Utility weight for badness-DVARS correlation reduction")
    parser.add_argument("--weight-segment-length", type=float, default=0.5, help="Utility weight for segment length")
    parser.add_argument("--weight-fragmentation", type=float, default=0.5, help="Utility weight for lower fragmentation")
    parser.add_argument("--retention-penalty", type=float, default=2.0, help="Penalty applied when retained fraction is below minimum")

    args = parser.parse_args()

    if args.n_thresholds < 3:
        raise ValueError("n_thresholds must be at least 3.")
    if args.backward_pad < 0 or args.forward_pad < 0:
        raise ValueError("Padding values must be nonnegative.")
    if args.min_segment_length < 1:
        raise ValueError("min_segment_length must be at least 1.")
    if not (0 <= args.min_retained_fraction <= 1):
        raise ValueError("min_retained_fraction must be between 0 and 1.")
    if args.target_retained_fraction is not None and not (0 <= args.target_retained_fraction <= 1):
        raise ValueError("target_retained_fraction must be between 0 and 1.")
    if args.target_censored_fraction is not None and not (0 <= args.target_censored_fraction <= 1):
        raise ValueError("target_censored_fraction must be between 0 and 1.")
    if args.target_retained_fraction is not None and args.target_censored_fraction is not None:
        raise ValueError("Specify only one of --target-retained-fraction or --target-censored-fraction.")

    return args


def load_composite_table(path: str) -> pd.DataFrame:
    """
    Load and validate the composite badness TSV.
    """
    if not os.path.exists(path):
        raise ValueError(f"Input TSV does not exist: {path}")

    try:
        df = pd.read_csv(path, sep="\t")
    except Exception as exc:
        raise ValueError(f"Could not read input TSV: {path}\n{exc}")

    required = ["frame_index", "composite_badness"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Input TSV is missing required columns: {missing}")

    if df["frame_index"].duplicated().any():
        raise ValueError("Input TSV contains duplicate frame_index values.")

    df = df.sort_values("frame_index").reset_index(drop=True)
    df["frame_index"] = pd.to_numeric(df["frame_index"], errors="raise").astype(int)
    df["composite_badness"] = pd.to_numeric(df["composite_badness"], errors="coerce")

    if "dvars" in df.columns:
        df["dvars"] = pd.to_numeric(df["dvars"], errors="coerce")
    else:
        df["dvars"] = np.nan

    if "std_dvars" in df.columns:
        df["std_dvars"] = pd.to_numeric(df["std_dvars"], errors="coerce")
    else:
        df["std_dvars"] = np.nan

    if "valid_for_diff" in df.columns:
        df["valid_for_diff"] = pd.to_numeric(df["valid_for_diff"], errors="coerce")
    else:
        df["valid_for_diff"] = 1.0

    return df


def make_threshold_grid(values: np.ndarray, threshold_min, threshold_max, n_thresholds: int) -> np.ndarray:
    """
    Create the threshold grid to test.
    """
    finite_vals = values[np.isfinite(values)]
    if finite_vals.size == 0:
        raise ValueError("composite_badness contains no finite values.")

    if threshold_min is None:
        threshold_min = float(np.percentile(finite_vals, 5))
    if threshold_max is None:
        threshold_max = float(np.percentile(finite_vals, 95))

    if threshold_max <= threshold_min:
        raise ValueError("threshold_max must be greater than threshold_min.")

    if n_thresholds < 3:
        raise ValueError("n_thresholds must be at least 3.")

    return np.linspace(threshold_min, threshold_max, n_thresholds)


def initial_keep_mask(composite_badness: np.ndarray, threshold: float) -> np.ndarray:
    """
    Initial keep mask before padding and segment cleanup.
    """
    finite = np.isfinite(composite_badness)
    return finite & (composite_badness <= threshold)


def apply_padding(keep: np.ndarray, backward_pad: int, forward_pad: int) -> np.ndarray:
    """
    Expand censoring around bad frames by padding in time.
    """
    n = keep.size
    censor = ~keep
    expanded = censor.copy()

    bad_idx = np.where(censor)[0]
    for idx in bad_idx:
        start = max(0, idx - backward_pad)
        stop = min(n, idx + forward_pad + 1)
        expanded[start:stop] = True

    return ~expanded


def apply_min_segment_length(keep: np.ndarray, min_segment_length: int) -> np.ndarray:
    """
    Remove retained segments shorter than the requested minimum length.
    """
    if min_segment_length <= 1:
        return keep.copy()

    keep = keep.copy()
    n = keep.size
    i = 0
    while i < n:
        if keep[i]:
            j = i
            while j < n and keep[j]:
                j += 1
            if (j - i) < min_segment_length:
                keep[i:j] = False
            i = j
        else:
            i += 1
    return keep


def contiguous_segment_lengths(keep: np.ndarray) -> List[int]:
    """
    Return lengths of retained contiguous segments.
    """
    lengths = []
    n = keep.size
    i = 0
    while i < n:
        if keep[i]:
            j = i
            while j < n and keep[j]:
                j += 1
            lengths.append(j - i)
            i = j
        else:
            i += 1
    return lengths


def safe_abs_corr(x: np.ndarray, y: np.ndarray) -> float:
    """
    Compute absolute correlation if valid, otherwise NaN.
    """
    finite = np.isfinite(x) & np.isfinite(y)
    x = x[finite]
    y = y[finite]

    if x.size < 3:
        return np.nan
    if np.std(x) == 0 or np.std(y) == 0:
        return np.nan

    return float(abs(np.corrcoef(x, y)[0, 1]))

def evaluate_threshold(
    df: pd.DataFrame,
    threshold: float,
    backward_pad: int,
    forward_pad: int,
    min_segment_length: int,
) -> Dict[str, object]:
    """
    Evaluate one threshold.
    """
    composite_badness = df["composite_badness"].to_numpy(dtype=float)
    dvars = df["dvars"].to_numpy(dtype=float)
    std_dvars = df["std_dvars"].to_numpy(dtype=float)
    valid_for_diff = pd.to_numeric(df["valid_for_diff"], errors="coerce").to_numpy(dtype=float) == 1

    keep = initial_keep_mask(composite_badness, threshold)
    keep = apply_padding(keep, backward_pad, forward_pad)
    keep = apply_min_segment_length(keep, min_segment_length)

    retained_n = int(np.sum(keep))
    retained_fraction = float(np.mean(keep))
    censored_fraction = float(1.0 - retained_fraction)

    seg_lengths = contiguous_segment_lengths(keep)
    n_segments = int(len(seg_lengths))
    median_segment_length = float(np.median(seg_lengths)) if seg_lengths else 0.0
    mean_segment_length = float(np.mean(seg_lengths)) if seg_lengths else 0.0

    dvars_valid = np.isfinite(dvars) & valid_for_diff
    std_dvars_valid = np.isfinite(std_dvars) & valid_for_diff
    dvars_retained_valid = keep & dvars_valid
    std_dvars_retained_valid = keep & std_dvars_valid

    mean_dvars_all = float(np.nanmean(dvars[dvars_valid])) if np.any(dvars_valid) else np.nan
    mean_dvars_retained = float(np.nanmean(dvars[dvars_retained_valid])) if np.any(dvars_retained_valid) else np.nan

    mean_std_dvars_all = float(np.nanmean(std_dvars[std_dvars_valid])) if np.any(std_dvars_valid) else np.nan
    mean_std_dvars_retained = float(np.nanmean(std_dvars[std_dvars_retained_valid])) if np.any(std_dvars_retained_valid) else np.nan

    if np.isfinite(mean_dvars_all) and mean_dvars_all != 0 and np.isfinite(mean_dvars_retained):
        dvars_reduction_fraction = float((mean_dvars_all - mean_dvars_retained) / mean_dvars_all)
    else:
        dvars_reduction_fraction = np.nan

    if np.isfinite(mean_std_dvars_all) and mean_std_dvars_all != 0 and np.isfinite(mean_std_dvars_retained):
        std_dvars_reduction_fraction = float((mean_std_dvars_all - mean_std_dvars_retained) / abs(mean_std_dvars_all))
    else:
        std_dvars_reduction_fraction = np.nan

    corr_all = safe_abs_corr(composite_badness[valid_for_diff], dvars[valid_for_diff])
    corr_retained = safe_abs_corr(composite_badness[keep & valid_for_diff], dvars[keep & valid_for_diff])
    corr_reduction = float(corr_all - corr_retained) if np.isfinite(corr_all) and np.isfinite(corr_retained) else np.nan

    return {
        "threshold": float(threshold),
        "retained_n_frames": retained_n,
        "retained_fraction": retained_fraction,
        "censored_fraction": censored_fraction,
        "n_segments": n_segments,
        "median_segment_length": median_segment_length,
        "mean_segment_length": mean_segment_length,
        "mean_dvars_all": mean_dvars_all,
        "mean_dvars_retained": mean_dvars_retained,
        "dvars_reduction_fraction": dvars_reduction_fraction,
        "mean_std_dvars_all": mean_std_dvars_all,
        "mean_std_dvars_retained": mean_std_dvars_retained,
        "std_dvars_reduction_fraction": std_dvars_reduction_fraction,
        "badness_dvars_abs_corr_all": corr_all,
        "badness_dvars_abs_corr_retained": corr_retained,
        "badness_dvars_corr_reduction": corr_reduction,
        "keep_mask": keep,
    }


def normalize_series(values: np.ndarray, higher_is_better: bool = True) -> np.ndarray:
    """
    Min-max normalize a vector to [0, 1], preserving NaN.
    """
    out = np.full(values.shape, np.nan, dtype=float)
    finite = np.isfinite(values)
    if np.sum(finite) == 0:
        return out

    v = values[finite]
    vmin = np.min(v)
    vmax = np.max(v)

    if vmax == vmin:
        out[finite] = 1.0
    else:
        out[finite] = (v - vmin) / (vmax - vmin)

    if not higher_is_better:
        out[finite] = 1.0 - out[finite]

    return out


def add_utility_score(
    summary_df: pd.DataFrame,
    min_retained_fraction: float,
    retention_penalty: float,
    weight_retention: float,
    weight_dvars_reduction: float,
    weight_std_dvars_reduction: float,
    weight_corr_reduction: float,
    weight_segment_length: float,
    weight_fragmentation: float,
) -> pd.DataFrame:
    """
    Add a utility score to the threshold summary table.
    """
    df = summary_df.copy()

    retention_score = normalize_series(df["retained_fraction"].to_numpy(dtype=float), higher_is_better=True)
    dvars_score = normalize_series(df["dvars_reduction_fraction"].to_numpy(dtype=float), higher_is_better=True)
    std_dvars_score = normalize_series(df["std_dvars_reduction_fraction"].to_numpy(dtype=float), higher_is_better=True)
    corr_score = normalize_series(df["badness_dvars_corr_reduction"].to_numpy(dtype=float), higher_is_better=True)
    seglen_score = normalize_series(df["median_segment_length"].to_numpy(dtype=float), higher_is_better=True)
    fragment_score = normalize_series(df["n_segments"].to_numpy(dtype=float), higher_is_better=False)

    utility = np.zeros(df.shape[0], dtype=float)

    def add_component(base: np.ndarray, comp: np.ndarray, weight: float) -> np.ndarray:
        finite = np.isfinite(comp)
        base[finite] += weight * comp[finite]
        return base

    utility = add_component(utility, retention_score, weight_retention)
    utility = add_component(utility, dvars_score, weight_dvars_reduction)
    utility = add_component(utility, std_dvars_score, weight_std_dvars_reduction)
    utility = add_component(utility, corr_score, weight_corr_reduction)
    utility = add_component(utility, seglen_score, weight_segment_length)
    utility = add_component(utility, fragment_score, weight_fragmentation)

    below_min = df["retained_fraction"].to_numpy(dtype=float) < min_retained_fraction
    penalty = np.zeros(df.shape[0], dtype=float)
    penalty[below_min] = retention_penalty

    df["utility_score"] = utility - penalty
    df["below_min_retained_fraction"] = below_min.astype(int)

    return df


def add_retention_quality_score(
    summary_df: pd.DataFrame,
    weight_dvars_reduction: float,
    weight_std_dvars_reduction: float,
    weight_corr_reduction: float,
    weight_segment_length: float,
    weight_fragmentation: float,
) -> pd.DataFrame:
    """
    Add a composite retained-data quality score for elbow detection on the
    retention-quality tradeoff curve.
    """
    df = summary_df.copy()

    dvars_score = normalize_series(df["dvars_reduction_fraction"].to_numpy(dtype=float), higher_is_better=True)
    std_dvars_score = normalize_series(df["std_dvars_reduction_fraction"].to_numpy(dtype=float), higher_is_better=True)
    corr_score = normalize_series(df["badness_dvars_corr_reduction"].to_numpy(dtype=float), higher_is_better=True)
    seglen_score = normalize_series(df["median_segment_length"].to_numpy(dtype=float), higher_is_better=True)
    fragment_score = normalize_series(df["n_segments"].to_numpy(dtype=float), higher_is_better=False)

    score = np.zeros(df.shape[0], dtype=float)
    weight_total = np.zeros(df.shape[0], dtype=float)

    def add_component(base: np.ndarray, wsum: np.ndarray, comp: np.ndarray, weight: float):
        finite = np.isfinite(comp)
        base[finite] += weight * comp[finite]
        wsum[finite] += weight
        return base, wsum

    score, weight_total = add_component(score, weight_total, dvars_score, weight_dvars_reduction)
    score, weight_total = add_component(score, weight_total, std_dvars_score, weight_std_dvars_reduction)
    score, weight_total = add_component(score, weight_total, corr_score, weight_corr_reduction)
    score, weight_total = add_component(score, weight_total, seglen_score, weight_segment_length)
    score, weight_total = add_component(score, weight_total, fragment_score, weight_fragmentation)

    out = np.full(df.shape[0], np.nan, dtype=float)
    valid = weight_total > 0
    out[valid] = score[valid] / weight_total[valid]

    df["retention_quality_score"] = out
    return df


def detect_elbow_1d(x: np.ndarray, y: np.ndarray) -> Tuple[int, np.ndarray]:
    """
    Detect an elbow using maximum perpendicular distance to the line joining
    the first and last finite points.

    Returns
    -------
    idx_global : int
        Index in the original array.
    distances_global : np.ndarray
        Array of elbow distances aligned to the original indexing.
    """
    distances_global = np.full(x.shape, np.nan, dtype=float)

    finite = np.isfinite(x) & np.isfinite(y)
    if np.sum(finite) < 3:
        finite_idx = np.where(finite)[0]
        return (int(finite_idx[0]) if finite_idx.size > 0 else 0), distances_global

    idx = np.where(finite)[0]
    xf = x[finite]
    yf = y[finite]

    x0, y0 = xf[0], yf[0]
    x1, y1 = xf[-1], yf[-1]

    denom = np.sqrt((y1 - y0) ** 2 + (x1 - x0) ** 2)
    if denom == 0:
        distances_global[idx] = 0.0
        return int(idx[0]), distances_global

    distances = np.abs((y1 - y0) * xf - (x1 - x0) * yf + x1 * y0 - y1 * x0) / denom
    distances_global[idx] = distances
    local_idx = int(np.argmax(distances))
    return int(idx[local_idx]), distances_global


def compute_pareto_efficient_mask(objectives: np.ndarray, maximize: List[bool]) -> np.ndarray:
    """
    Compute Pareto-efficient rows.

    Parameters
    ----------
    objectives : array, shape n_rows x n_objectives
    maximize : list of bool
        True if that objective should be maximized, False if minimized.
    """
    if objectives.ndim != 2:
        raise ValueError("objectives must be a 2D array")
    if objectives.shape[1] != len(maximize):
        raise ValueError("Length of maximize must match number of objective columns")

    transformed = objectives.copy().astype(float)
    for j, want_max in enumerate(maximize):
        if not want_max:
            transformed[:, j] = -transformed[:, j]

    n = transformed.shape[0]
    efficient = np.ones(n, dtype=bool)

    finite_rows = np.all(np.isfinite(transformed), axis=1)
    efficient[~finite_rows] = False

    valid_idx = np.where(finite_rows)[0]
    for i in valid_idx:
        if not efficient[i]:
            continue
        for k in valid_idx:
            if i == k:
                continue
            no_worse = np.all(transformed[k] >= transformed[i])
            strictly_better = np.any(transformed[k] > transformed[i])
            if no_worse and strictly_better:
                efficient[i] = False
                break

    return efficient


def select_threshold_row(
    summary_df: pd.DataFrame,
    selection_method: str,
    min_retained_fraction: float,
    min_median_segment_length: float,
    max_n_segments: int,
    target_retained_fraction: float,
    target_censored_fraction: float,
) -> Tuple[int, str]:
    """
    Select the final threshold row index and return a short rationale string.
    """
    df = summary_df.copy()

    if selection_method == "utility_max":
        finite = np.isfinite(df["utility_score"].to_numpy(dtype=float))
        if not np.any(finite):
            raise ValueError("No finite utility_score values available for utility_max.")
        idx = int(np.nanargmax(df["utility_score"].to_numpy(dtype=float)))
        return idx, "Selected threshold with maximum utility_score."

    if selection_method == "constrained_utility":
        ok = np.ones(df.shape[0], dtype=bool)
        ok &= df["retained_fraction"].to_numpy(dtype=float) >= min_retained_fraction
        ok &= df["median_segment_length"].to_numpy(dtype=float) >= min_median_segment_length
        if max_n_segments is not None:
            ok &= df["n_segments"].to_numpy(dtype=float) <= max_n_segments

        finite_utility = np.isfinite(df["utility_score"].to_numpy(dtype=float))
        candidates = np.where(ok & finite_utility)[0]

        if candidates.size == 0:
            idx = int(np.nanargmax(df["utility_score"].to_numpy(dtype=float)))
            return idx, (
                "No threshold satisfied all constraints; "
                "fell back to maximum utility_score."
            )

        best_local = int(np.argmax(df.loc[candidates, "utility_score"].to_numpy(dtype=float)))
        idx = int(candidates[best_local])
        return idx, "Selected highest-utility threshold among constraint-satisfying candidates."

    if selection_method == "elbow_utility":
        x = df["threshold"].to_numpy(dtype=float)
        y = df["utility_score"].to_numpy(dtype=float)
        idx, distances = detect_elbow_1d(x, y)
        df["elbow_distance_utility"] = distances
        summary_df["elbow_distance_utility"] = distances
        return idx, "Selected elbow of utility-versus-threshold curve."

    if selection_method == "elbow_retention_quality":
        x = df["retained_fraction"].to_numpy(dtype=float)
        y = df["retention_quality_score"].to_numpy(dtype=float)
        idx, distances = detect_elbow_1d(x, y)
        df["elbow_distance_retention_quality"] = distances
        summary_df["elbow_distance_retention_quality"] = distances
        return idx, "Selected elbow of retained-fraction versus retention-quality curve."

    if selection_method == "pareto":
        obj = np.column_stack([
            df["retained_fraction"].to_numpy(dtype=float),
            df["retention_quality_score"].to_numpy(dtype=float),
            df["badness_dvars_corr_reduction"].to_numpy(dtype=float),
            df["n_segments"].to_numpy(dtype=float),
            df["median_segment_length"].to_numpy(dtype=float),
        ])
        pareto_mask = compute_pareto_efficient_mask(
            obj,
            maximize=[True, True, True, False, True],
        )
        summary_df["pareto_efficient"] = pareto_mask.astype(int)

        candidates = np.where(pareto_mask & np.isfinite(df["utility_score"].to_numpy(dtype=float)))[0]
        if candidates.size == 0:
            finite = np.isfinite(df["utility_score"].to_numpy(dtype=float))
            if not np.any(finite):
                raise ValueError("No finite utility_score values available for pareto fallback.")
            idx = int(np.nanargmax(df["utility_score"].to_numpy(dtype=float)))
            return idx, "No finite Pareto candidates; fell back to maximum utility_score."

        best_local = int(np.argmax(df.loc[candidates, "utility_score"].to_numpy(dtype=float)))
        idx = int(candidates[best_local])
        return idx, "Selected utility-maximizing threshold from Pareto-efficient candidates."

    if selection_method == "percentile_target":
        if target_retained_fraction is None and target_censored_fraction is None:
            raise ValueError(
                "percentile_target requires exactly one of "
                "--target-retained-fraction or --target-censored-fraction."
            )

        if target_retained_fraction is not None:
            distances = np.abs(df["retained_fraction"].to_numpy(dtype=float) - target_retained_fraction)
            finite = np.isfinite(distances)
            if not np.any(finite):
                raise ValueError("No finite retained_fraction values available for percentile_target.")
            idx = int(np.nanargmin(distances))
            return idx, "Selected threshold closest to requested retained fraction."

        distances = np.abs(df["censored_fraction"].to_numpy(dtype=float) - target_censored_fraction)
        finite = np.isfinite(distances)
        if not np.any(finite):
            raise ValueError("No finite censored_fraction values available for percentile_target.")
        idx = int(np.nanargmin(distances))
        return idx, "Selected threshold closest to requested censored fraction."

    raise ValueError(f"Unknown selection_method: {selection_method}")


def build_threshold_summary(
    df: pd.DataFrame,
    thresholds: np.ndarray,
    backward_pad: int,
    forward_pad: int,
    min_segment_length: int,
    min_retained_fraction: float,
    retention_penalty: float,
    weight_retention: float,
    weight_dvars_reduction: float,
    weight_std_dvars_reduction: float,
    weight_corr_reduction: float,
    weight_segment_length: float,
    weight_fragmentation: float,
) -> pd.DataFrame:
    """
    Evaluate all thresholds and assemble the summary table.
    """
    rows = []
    for thr in thresholds:
        rows.append(
            evaluate_threshold(
                df=df,
                threshold=float(thr),
                backward_pad=backward_pad,
                forward_pad=forward_pad,
                min_segment_length=min_segment_length,
            )
        )

    summary_df = pd.DataFrame(rows)

    summary_df = add_utility_score(
        summary_df=summary_df,
        min_retained_fraction=min_retained_fraction,
        retention_penalty=retention_penalty,
        weight_retention=weight_retention,
        weight_dvars_reduction=weight_dvars_reduction,
        weight_std_dvars_reduction=weight_std_dvars_reduction,
        weight_corr_reduction=weight_corr_reduction,
        weight_segment_length=weight_segment_length,
        weight_fragmentation=weight_fragmentation,
    )

    summary_df = add_retention_quality_score(
        summary_df=summary_df,
        weight_dvars_reduction=weight_dvars_reduction,
        weight_std_dvars_reduction=weight_std_dvars_reduction,
        weight_corr_reduction=weight_corr_reduction,
        weight_segment_length=weight_segment_length,
        weight_fragmentation=weight_fragmentation,
    )

    if "pareto_efficient" not in summary_df.columns:
        summary_df["pareto_efficient"] = 0
    if "elbow_distance_utility" not in summary_df.columns:
        summary_df["elbow_distance_utility"] = np.nan
    if "elbow_distance_retention_quality" not in summary_df.columns:
        summary_df["elbow_distance_retention_quality"] = np.nan

    return summary_df

def plot_framewise_diagnostics(
    df: pd.DataFrame,
    selected_row: pd.Series,
    out_path: str,
) -> None:
    """
    Plot framewise diagnostics including raw metrics, scaled badness columns,
    composite badness, threshold, and final keep-censor strip.
    """
    frame_index = df["frame_index"].to_numpy(dtype=int)
    threshold = float(selected_row["threshold"])
    keep_mask = np.asarray(selected_row["keep_mask"], dtype=bool)

    bookkeeping_cols = {
        "frame_index",
        "valid_for_diff",
        "n_metrics_present",
        "composite_badness",
    }

    raw_metric_cols = []
    scaled_badness_cols = []

    for col in df.columns:
        if col in bookkeeping_cols:
            continue
        if col.endswith("_scaled_badness"):
            scaled_badness_cols.append(col)
            continue
        if pd.api.types.is_numeric_dtype(df[col]):
            raw_metric_cols.append(col)

    n_panels = 4
    fig, axes = plt.subplots(
        n_panels,
        1,
        figsize=(14, 10),
        sharex=True,
        constrained_layout=True,
    )

    ax = axes[0]
    for col in raw_metric_cols:
        vals = pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=float)
        if np.any(np.isfinite(vals)):
            ax.plot(frame_index, vals, linewidth=1.0, alpha=0.85, label=col)
    ax.set_title("Raw framewise metrics")
    ax.set_ylabel("Raw value")
    if len(raw_metric_cols) > 0:
        ax.legend(loc="upper right", fontsize=8, ncol=2)

    ax = axes[1]
    for col in scaled_badness_cols:
        vals = pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=float)
        if np.any(np.isfinite(vals)):
            ax.plot(frame_index, vals, linewidth=1.0, alpha=0.9, label=col)
    ax.set_title("Scaled badness components")
    ax.set_ylabel("Scaled badness")
    if len(scaled_badness_cols) > 0:
        ax.legend(loc="upper right", fontsize=8, ncol=2)

    ax = axes[2]
    comp = pd.to_numeric(df["composite_badness"], errors="coerce").to_numpy(dtype=float)
    ax.plot(frame_index, comp, color="black", linewidth=1.2, label="composite_badness")
    ax.axhline(threshold, color="red", linestyle="--", linewidth=1.2, label=f"threshold = {threshold:.4g}")
    ax.set_title("Composite badness and selected threshold")
    ax.set_ylabel("Composite badness")
    ax.legend(loc="upper right", fontsize=8)

    ax = axes[3]
    keep_numeric = keep_mask.astype(int)
    ax.step(frame_index, keep_numeric, where="mid", color="green", linewidth=1.2)
    ax.set_ylim(-0.1, 1.1)
    ax.set_yticks([0, 1])
    ax.set_yticklabels(["censor", "keep"])
    ax.set_title("Final censor decision")
    ax.set_ylabel("Decision")
    ax.set_xlabel("Frame index")

    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_threshold_diagnostics(
    summary_df: pd.DataFrame,
    selected_idx: int,
    selection_method: str,
    out_path: str,
) -> None:
    """
    Plot threshold sweep diagnostics and elbow or Pareto information.
    """
    thr = summary_df["threshold"].to_numpy(dtype=float)
    selected_thr = float(summary_df.loc[selected_idx, "threshold"])

    fig, axes = plt.subplots(
        3,
        2,
        figsize=(14, 12),
        constrained_layout=True,
    )
    axes = axes.ravel()

    ax = axes[0]
    ax.plot(thr, summary_df["retained_fraction"], label="retained_fraction")
    ax.plot(thr, summary_df["censored_fraction"], label="censored_fraction")
    ax.axvline(selected_thr, color="red", linestyle="--")
    ax.set_title("Retention and censoring")
    ax.set_xlabel("Threshold")
    ax.set_ylabel("Fraction")
    ax.legend(fontsize=8)

    ax = axes[1]
    if "dvars_reduction_fraction" in summary_df.columns:
        ax.plot(thr, summary_df["dvars_reduction_fraction"], label="dvars_reduction_fraction")
    if "std_dvars_reduction_fraction" in summary_df.columns:
        ax.plot(thr, summary_df["std_dvars_reduction_fraction"], label="std_dvars_reduction_fraction")
    if "badness_dvars_corr_reduction" in summary_df.columns:
        ax.plot(thr, summary_df["badness_dvars_corr_reduction"], label="badness_dvars_corr_reduction")
    ax.axvline(selected_thr, color="red", linestyle="--")
    ax.set_title("Quality-improvement metrics")
    ax.set_xlabel("Threshold")
    ax.set_ylabel("Improvement")
    ax.legend(fontsize=8)

    ax = axes[2]
    ax.plot(thr, summary_df["n_segments"], label="n_segments")
    ax.axvline(selected_thr, color="red", linestyle="--")
    ax.set_title("Fragmentation")
    ax.set_xlabel("Threshold")
    ax.set_ylabel("Number of retained segments")
    ax.legend(fontsize=8)

    ax = axes[3]
    ax.plot(thr, summary_df["median_segment_length"], label="median_segment_length")
    ax.plot(thr, summary_df["mean_segment_length"], label="mean_segment_length")
    ax.axvline(selected_thr, color="red", linestyle="--")
    ax.set_title("Retained segment lengths")
    ax.set_xlabel("Threshold")
    ax.set_ylabel("Frames")
    ax.legend(fontsize=8)

    ax = axes[4]
    ax.plot(thr, summary_df["utility_score"], label="utility_score", color="black")
    if "elbow_distance_utility" in summary_df.columns and np.any(np.isfinite(summary_df["elbow_distance_utility"])):
        ax2 = ax.twinx()
        ax2.plot(thr, summary_df["elbow_distance_utility"], label="elbow_distance_utility", color="purple", alpha=0.6)
        ax2.set_ylabel("Elbow distance")
    ax.axvline(selected_thr, color="red", linestyle="--")
    ax.set_title("Utility curve")
    ax.set_xlabel("Threshold")
    ax.set_ylabel("Utility")
    ax.legend(fontsize=8, loc="upper left")

    ax = axes[5]
    if selection_method == "elbow_retention_quality":
        x = summary_df["retained_fraction"].to_numpy(dtype=float)
        y = summary_df["retention_quality_score"].to_numpy(dtype=float)
        ax.plot(x, y, color="black", linewidth=1.0)
        ax.scatter(x, y, s=18, alpha=0.8)
        if "elbow_distance_retention_quality" in summary_df.columns:
            finite = np.isfinite(summary_df["elbow_distance_retention_quality"].to_numpy(dtype=float))
            if np.any(finite):
                idx_best = int(np.nanargmax(summary_df["elbow_distance_retention_quality"].to_numpy(dtype=float)))
                ax.scatter(
                    x[idx_best],
                    y[idx_best],
                    color="red",
                    s=50,
                    label="selected elbow",
                    zorder=5,
                )
        ax.set_title("Retention-quality elbow space")
        ax.set_xlabel("Retained fraction")
        ax.set_ylabel("Retention quality score")
        ax.legend(fontsize=8)
    elif selection_method == "pareto":
        x = summary_df["retained_fraction"].to_numpy(dtype=float)
        y = summary_df["retention_quality_score"].to_numpy(dtype=float)
        pareto = summary_df["pareto_efficient"].to_numpy(dtype=int) == 1
        ax.scatter(x[~pareto], y[~pareto], s=18, alpha=0.5, label="non-Pareto")
        ax.scatter(x[pareto], y[pareto], s=30, alpha=0.9, label="Pareto-efficient")
        ax.scatter(
            x[selected_idx],
            y[selected_idx],
            color="red",
            s=50,
            label="selected",
            zorder=5,
        )
        ax.set_title("Pareto view")
        ax.set_xlabel("Retained fraction")
        ax.set_ylabel("Retention quality score")
        ax.legend(fontsize=8)
    else:
        ax.plot(thr, summary_df["retention_quality_score"], label="retention_quality_score")
        if "elbow_distance_retention_quality" in summary_df.columns and np.any(np.isfinite(summary_df["elbow_distance_retention_quality"])):
            ax2 = ax.twinx()
            ax2.plot(
                thr,
                summary_df["elbow_distance_retention_quality"],
                label="elbow_distance_retention_quality",
                color="purple",
                alpha=0.6,
            )
            ax2.set_ylabel("Elbow distance")
        ax.axvline(selected_thr, color="red", linestyle="--")
        ax.set_title("Retention quality")
        ax.set_xlabel("Threshold")
        ax.set_ylabel("Score")
        ax.legend(fontsize=8)

    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def write_censor_vector(path: str, keep_mask: np.ndarray) -> None:
    """
    Write one-row tab-separated censor vector with no header.
    1 = keep, 0 = censor
    """
    row = "\t".join(str(int(v)) for v in keep_mask.astype(int).tolist())
    with open(path, "w", encoding="utf-8") as f:
        f.write(row)
        f.write("\n")


def write_report(
    path: str,
    composite_tsv: str,
    args,
    summary_df: pd.DataFrame,
    selected_idx: int,
    rationale: str,
) -> None:
    """
    Write a human-readable threshold-optimization report.
    """
    row = summary_df.loc[selected_idx]

    lines = []
    lines.append("Threshold Optimization Report")
    lines.append("=" * 80)
    lines.append("")
    lines.append("Purpose")
    lines.append("-" * 80)
    lines.append(
        "This report summarizes threshold optimization on composite_badness for "
        "frame censoring. The selected threshold reflects a practical tradeoff "
        "between retained data, likely artifact reduction, and continuity of "
        "retained segments."
    )
    lines.append("")
    lines.append("Input")
    lines.append("-" * 80)
    lines.append(f"Composite TSV: {composite_tsv}")
    lines.append("")
    lines.append("Threshold sweep settings")
    lines.append("-" * 80)
    lines.append(f"selection_method: {args.selection_method}")
    lines.append(f"threshold_min: {args.threshold_min}")
    lines.append(f"threshold_max: {args.threshold_max}")
    lines.append(f"n_thresholds: {args.n_thresholds}")
    lines.append(f"backward_pad: {args.backward_pad}")
    lines.append(f"forward_pad: {args.forward_pad}")
    lines.append(f"min_segment_length: {args.min_segment_length}")
    lines.append(f"min_retained_fraction: {args.min_retained_fraction}")
    lines.append(f"min_median_segment_length: {args.min_median_segment_length}")
    lines.append(f"max_n_segments: {args.max_n_segments}")
    lines.append(f"target_retained_fraction: {args.target_retained_fraction}")
    lines.append(f"target_censored_fraction: {args.target_censored_fraction}")
    lines.append("")
    lines.append("Utility weights")
    lines.append("-" * 80)
    lines.append(f"weight_retention: {args.weight_retention}")
    lines.append(f"weight_dvars_reduction: {args.weight_dvars_reduction}")
    lines.append(f"weight_std_dvars_reduction: {args.weight_std_dvars_reduction}")
    lines.append(f"weight_corr_reduction: {args.weight_corr_reduction}")
    lines.append(f"weight_segment_length: {args.weight_segment_length}")
    lines.append(f"weight_fragmentation: {args.weight_fragmentation}")
    lines.append(f"retention_penalty: {args.retention_penalty}")
    lines.append("")
    lines.append("Selected threshold")
    lines.append("-" * 80)
    lines.append(f"threshold: {row['threshold']}")
    lines.append(f"rationale: {rationale}")
    lines.append("")
    lines.append("Selected threshold metrics")
    lines.append("-" * 80)
    keys = [
        "retained_n_frames",
        "retained_fraction",
        "censored_fraction",
        "n_segments",
        "median_segment_length",
        "mean_segment_length",
        "mean_dvars_all",
        "mean_dvars_retained",
        "dvars_reduction_fraction",
        "mean_std_dvars_all",
        "mean_std_dvars_retained",
        "std_dvars_reduction_fraction",
        "badness_dvars_abs_corr_all",
        "badness_dvars_abs_corr_retained",
        "badness_dvars_corr_reduction",
        "retention_quality_score",
        "utility_score",
        "below_min_retained_fraction",
        "pareto_efficient",
        "elbow_distance_utility",
        "elbow_distance_retention_quality",
    ]
    for key in keys:
        if key in row.index:
            lines.append(f"{key}: {row[key]}")
    lines.append("")
    lines.append("Interpretation")
    lines.append("-" * 80)
    lines.append(
        "Higher retained_fraction indicates more data preserved. Higher DVARS "
        "or standardized DVARS reduction indicates lower average retained "
        "artifact burden relative to the full valid-for-diff set. Lower "
        "n_segments and higher segment lengths indicate less fragmentation."
    )
    lines.append("")
    lines.append(
        "The selected threshold should be reviewed jointly with the framewise "
        "diagnostic figure and threshold sweep figure. No single method implies "
        "a universally correct censoring threshold."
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

    if args.selection_method == "percentile_target":
        supplied = int(args.target_retained_fraction is not None) + int(args.target_censored_fraction is not None)
        if supplied != 1:
            raise ValueError(
                "When using selection_method=percentile_target, specify exactly one of "
                "--target-retained-fraction or --target-censored-fraction."
            )

    df = load_composite_table(args.composite_tsv)

    thresholds = make_threshold_grid(
        values=df["composite_badness"].to_numpy(dtype=float),
        threshold_min=args.threshold_min,
        threshold_max=args.threshold_max,
        n_thresholds=args.n_thresholds,
    )

    summary_df = build_threshold_summary(
        df=df,
        thresholds=thresholds,
        backward_pad=args.backward_pad,
        forward_pad=args.forward_pad,
        min_segment_length=args.min_segment_length,
        min_retained_fraction=args.min_retained_fraction,
        retention_penalty=args.retention_penalty,
        weight_retention=args.weight_retention,
        weight_dvars_reduction=args.weight_dvars_reduction,
        weight_std_dvars_reduction=args.weight_std_dvars_reduction,
        weight_corr_reduction=args.weight_corr_reduction,
        weight_segment_length=args.weight_segment_length,
        weight_fragmentation=args.weight_fragmentation,
    )

    selected_idx, rationale = select_threshold_row(
        summary_df=summary_df,
        selection_method=args.selection_method,
        min_retained_fraction=args.min_retained_fraction,
        min_median_segment_length=args.min_median_segment_length,
        max_n_segments=args.max_n_segments,
        target_retained_fraction=args.target_retained_fraction,
        target_censored_fraction=args.target_censored_fraction,
    )

    selected_row = summary_df.loc[selected_idx].copy()
    keep_mask = np.asarray(selected_row["keep_mask"], dtype=bool)

    summary_out_df = summary_df.copy()
    summary_out_df["selected"] = 0
    summary_out_df.loc[selected_idx, "selected"] = 1
    summary_out_df["selection_method"] = args.selection_method
    summary_out_df["selection_rationale"] = ""
    summary_out_df.loc[selected_idx, "selection_rationale"] = rationale
    summary_out_df = summary_out_df.drop(columns=["keep_mask"])

    summary_out_df.to_csv(args.summary_out, sep="\t", index=False)
    write_censor_vector(args.censor_out, keep_mask=keep_mask)

    plot_framewise_diagnostics(
        df=df,
        selected_row=selected_row,
        out_path=args.framewise_figure_out,
    )

    plot_threshold_diagnostics(
        summary_df=summary_df,
        selected_idx=selected_idx,
        selection_method=args.selection_method,
        out_path=args.threshold_figure_out,
    )

    write_report(
        path=args.report_out,
        composite_tsv=args.composite_tsv,
        args=args,
        summary_df=summary_df,
        selected_idx=selected_idx,
        rationale=rationale,
    )

    print(f"Wrote censor vector: {args.censor_out}")
    print(f"Wrote threshold summary TSV: {args.summary_out}")
    print(f"Wrote report: {args.report_out}")
    print(f"Wrote framewise diagnostics figure: {args.framewise_figure_out}")
    print(f"Wrote threshold diagnostics figure: {args.threshold_figure_out}")
    print(f"Selected threshold: {selected_row['threshold']}")
    print(f"Selection method: {args.selection_method}")
    print(f"Rationale: {rationale}")


if __name__ == "__main__":
    main()
