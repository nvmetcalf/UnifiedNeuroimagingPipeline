#!/usr/bin/env python3
"""
compute_dvars.py

Purpose
-------
Compute DVARS and a robust standardized DVARS from a 4D NIfTI timeseries.

This script is intended for framewise quality assessment of fMRI-like data.
It computes per-frame intensity-change metrics that can later be combined with
motion metrics or other framewise quality measures in a censoring workflow.

Inputs
------
Required
- A 4D NIfTI timeseries

Optional
- A 3D mask NIfTI defining which voxels to include in DVARS computation

Outputs
-------
1. A TSV file with one row per frame and columns:
   - frame_index
   - dvars
   - std_dvars
   - valid_for_diff

2. An optional human-readable text report summarizing:
   - input data
   - mask usage
   - number of frames
   - number of voxels used
   - DVARS summary statistics
   - interpretation guidance
   - citations

Definition of DVARS
-------------------
DVARS is the root mean square of voxelwise temporal differences between
consecutive frames, computed over voxels in the analysis mask.

If X[v, t] is the signal at voxel v and frame t, then for frame t > 0:

    DVARS[t] = sqrt mean_v of [ X[v, t] - X[v, t-1] ] squared

The first frame has no preceding frame, so by convention this script sets:

    DVARS[0] = 0

Standardized DVARS in this script
---------------------------------
This script also computes a robust standardized DVARS:

    std_dvars[t] = [ dvars[t] - median dvars ] / IQR dvars

where IQR is the interquartile range.

For methodological consistency, the median and IQR used for standardization
are estimated only from frames with valid temporal differences, meaning all
frames except the first. The first frame is then assigned std_dvars[0] = 0
by convention.

DVARS modes
-----------
raw
  Compute DVARS directly from the input voxel intensities.

percent
  First scale each voxel timeseries by its own mean and multiply by 100,
  then compute DVARS on those percent-scaled values.

Interpretation
--------------
Higher DVARS usually indicates greater frame-to-frame intensity change.
This may reflect:
- motion-related artifact
- abrupt physiological or scanner-related changes
- other transient signal instability

A high DVARS frame is not automatically unusable, but it is often a useful
indicator of candidate artifact frames, especially when interpreted jointly
with framewise motion metrics and other QC measures.

Limitations
-----------
- DVARS depends on the mask used.
- DVARS magnitude depends on scaling and preprocessing.
- The first frame is assigned 0 by convention, not because it is necessarily
  artifact-free.
- This script computes a practical robust standardized DVARS, not a full
  inferential DVARS statistic.

Expected downstream usage
-------------------------
The output TSV from this script is intended to be used by:

1. build_composite_badness.py
   This script will combine dvars and std_dvars with other per-frame metrics.

2. optimize_censor_threshold.py
   This later script will use the combined badness score to choose a censoring
   threshold and write a tab-separated 1-or-0 censor vector.

Citations
---------
DVARS and related QC concepts:
- Smyser CD, Snyder AZ, Neil JJ. Functional connectivity MRI in infants:
  exploration of the functional organization of the developing brain.
  NeuroImage. 2011;56(3):1437-1452.

- Afyouni S, Nichols TE. Insight and inference for DVARS.
  NeuroImage. 2018;172:291-312.

Best practices and QC context:
- Nichols TE, Das S, Eickhoff SB, et al. Best practices in data analysis and
  sharing in neuroimaging using MRI. Nat Neurosci. 2017;20(3):299-303.
"""

import argparse
import os
import sys
from typing import Optional

import nibabel as nib
import numpy as np
import pandas as pd


def build_usage_text() -> str:
    """
    Return a detailed usage/help message.
    """
    return """
compute_dvars.py

Purpose
-------
Compute DVARS and robust standardized DVARS from a 4D NIfTI timeseries.

This script is the first step in a modular frame-censoring workflow.

It produces a per-frame TSV that can be used by:
- build_composite_badness.py
- optimize_censor_threshold.py

Required input
--------------
--nifti
  Path to a 4D NIfTI timeseries.

Required output
---------------
--out-tsv
  Path to the output TSV file containing one row per frame.

Optional inputs
---------------
--mask
  Optional 3D mask NIfTI. If provided, DVARS is computed only inside voxels
  where mask > 0.

--mode
  DVARS computation mode.
  Choices:
  - raw
  - percent

Optional outputs
----------------
--report-out
  Optional human-readable text report explaining inputs, summary statistics,
  interpretation, and citations.

How DVARS is computed
---------------------
For each frame after the first, compute the voxelwise difference from the
previous frame, square it, average across voxels, and take the square root.

For frame t > 0:

  DVARS[t] = sqrt mean over voxels of [ X[t] - X[t-1] ] squared

The first frame has no previous frame, so this script sets:
  DVARS[0] = 0

How standardized DVARS is computed here
---------------------------------------
This script computes a robust standardized DVARS as:

  std_dvars = [ dvars - median dvars ] / IQR dvars

The median and IQR are estimated only from frames with valid temporal
differences, meaning all frames except the first. The first frame is then
assigned std_dvars[0] = 0 by convention.

Output TSV columns
------------------
frame_index
  Zero-based frame number.

dvars
  DVARS value for that frame.

std_dvars
  Robust standardized DVARS.

valid_for_diff
  0 for the first frame because it has no predecessor.
  1 for all subsequent frames.

What the next script needs
--------------------------
The next script, build_composite_badness.py, will use the TSV from this script.
It expects these columns to be present:
- frame_index
- dvars
- std_dvars
- valid_for_diff
""".strip()


def parse_args():
    """
    Parse command-line arguments.
    """
    if len(sys.argv) == 1:
        print(build_usage_text())
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="Compute DVARS and robust standardized DVARS from a 4D NIfTI timeseries."
    )
    parser.add_argument("--nifti", required=True, help="Input 4D NIfTI timeseries.")
    parser.add_argument("--out-tsv", required=True, help="Output TSV file with per-frame DVARS metrics.")
    parser.add_argument("--mask", default=None, help="Optional 3D mask NIfTI. Voxels with mask > 0 are used.")
    parser.add_argument("--mode", choices=["raw", "percent"], default="raw", help="DVARS computation mode.")
    parser.add_argument("--report-out", default=None, help="Optional human-readable text report.")
    return parser.parse_args()


def load_nifti_checked(path: str) -> nib.Nifti1Image:
    if not os.path.exists(path):
        raise ValueError(f"Input NIfTI does not exist: {path}")
    try:
        return nib.load(path)
    except Exception as exc:
        raise ValueError(f"Could not load NIfTI file: {path}\n{exc}")


def load_mask_checked(mask_path: Optional[str], reference_img: nib.Nifti1Image) -> np.ndarray:
    spatial_shape = reference_img.shape[:3]

    if mask_path is None:
        return np.ones(spatial_shape, dtype=bool)

    if not os.path.exists(mask_path):
        raise ValueError(f"Mask NIfTI does not exist: {mask_path}")

    try:
        mask_img = nib.load(mask_path)
    except Exception as exc:
        raise ValueError(f"Could not load mask NIfTI: {mask_path}\n{exc}")

    if len(mask_img.shape) != 3:
        raise ValueError(f"Mask must be 3D. Found shape {mask_img.shape} for mask: {mask_path}")

    if mask_img.shape != spatial_shape:
        raise ValueError(
            "Mask spatial shape does not match input NIfTI.\n"
            f"Mask shape: {mask_img.shape}\n"
            f"Input spatial shape: {spatial_shape}"
        )

    if not np.allclose(mask_img.affine, reference_img.affine, atol=1e-5):
        raise ValueError("Mask affine does not match input NIfTI affine.")

    mask_data = mask_img.get_fdata()
    mask = mask_data > 0

    if np.count_nonzero(mask) == 0:
        raise ValueError("Mask contains no nonzero voxels.")

    return mask


def extract_masked_timeseries(img: nib.Nifti1Image, mask: np.ndarray) -> np.ndarray:
    if len(img.shape) != 4:
        raise ValueError(f"Expected a 4D NIfTI. Found shape: {img.shape}")

    data = img.get_fdata(dtype=np.float32)

    if data.shape[3] < 2:
        raise ValueError("Input NIfTI must contain at least 2 frames.")

    masked = data[mask]

    if masked.ndim != 2:
        raise ValueError(
            "Unexpected masked data shape. Expected [n_voxels, n_frames]. "
            f"Found shape: {masked.shape}"
        )

    if masked.shape[0] == 0:
        raise ValueError("Mask selected zero voxels.")

    return masked


def percent_scale_voxelwise(masked_data: np.ndarray) -> tuple[np.ndarray, int]:
    """
    Convert each voxel timeseries to percent of its own mean.

    Returns
    -------
    scaled_data : np.ndarray
        Percent-scaled timeseries.
    n_zero_mean_voxels : int
        Number of voxels whose mean was zero and therefore became NaN.
    """
    voxel_means = np.mean(masked_data, axis=1, keepdims=True)
    zero_mean = voxel_means == 0
    n_zero_mean_voxels = int(np.sum(zero_mean))
    voxel_means = voxel_means.astype(float)
    voxel_means[zero_mean] = np.nan
    scaled = 100.0 * masked_data / voxel_means
    return scaled, n_zero_mean_voxels


def compute_dvars_from_masked_data(masked_data: np.ndarray) -> np.ndarray:
    n_voxels, n_frames = masked_data.shape
    diffs = np.diff(masked_data, axis=1)
    dvars = np.zeros(n_frames, dtype=float)
    dvars[1:] = np.sqrt(np.nanmean(diffs ** 2, axis=0))
    return dvars


def robust_standardize(values: np.ndarray) -> np.ndarray:
    med = np.nanmedian(values)
    q25 = np.nanpercentile(values, 25)
    q75 = np.nanpercentile(values, 75)
    iqr = q75 - q25

    if not np.isfinite(iqr) or iqr == 0:
        return np.zeros_like(values, dtype=float)

    return (values - med) / iqr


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


def write_report(
    path: str,
    nifti_path: str,
    mask_path: Optional[str],
    mode: str,
    n_frames: int,
    n_voxels: int,
    n_zero_mean_voxels: int,
    dvars_summary: dict,
    std_dvars_summary: dict,
) -> None:
    lines = []
    lines.append("DVARS Computation Report")
    lines.append("=" * 80)
    lines.append("")
    lines.append("Purpose")
    lines.append("-" * 80)
    lines.append(
        "This report summarizes DVARS computation from a 4D NIfTI timeseries. "
        "The resulting per-frame TSV is intended for downstream framewise "
        "quality assessment and censoring workflows."
    )
    lines.append("")
    lines.append("Inputs")
    lines.append("-" * 80)
    lines.append(f"Input NIfTI: {nifti_path}")
    lines.append(f"Mask NIfTI: {mask_path if mask_path is not None else 'not provided; all voxels used'}")
    lines.append(f"DVARS mode: {mode}")
    lines.append(f"Number of frames: {n_frames}")
    lines.append(f"Number of voxels used: {n_voxels}")
    if mode == "percent":
        lines.append(f"Zero-mean voxels in percent mode: {n_zero_mean_voxels}")
    lines.append("")
    lines.append("Method")
    lines.append("-" * 80)
    lines.append(
        "DVARS was computed as the root mean square of voxelwise temporal "
        "differences between consecutive frames within the analysis mask."
    )
    lines.append("")
    lines.append("The first frame has no predecessor, so this script sets:")
    lines.append("  dvars[0] = 0")
    lines.append("  std_dvars[0] = 0")
    lines.append("")
    lines.append(
        "A robust standardized DVARS was also computed using median and IQR "
        "estimated only from frames with valid temporal differences."
    )
    lines.append("")
    lines.append("DVARS summary statistics")
    lines.append("-" * 80)
    for key in ["n_finite", "mean", "std", "median", "min", "max", "p05", "p25", "p75", "p95"]:
        lines.append(f"{key:>10}: {dvars_summary[key]}")
    lines.append("")
    lines.append("Standardized DVARS summary statistics")
    lines.append("-" * 80)
    for key in ["n_finite", "mean", "std", "median", "min", "max", "p05", "p25", "p75", "p95"]:
        lines.append(f"{key:>10}: {std_dvars_summary[key]}")
    lines.append("")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        f.write("\n")


def main():
    args = parse_args()

    img = load_nifti_checked(args.nifti)
    mask = load_mask_checked(args.mask, img)
    masked_data = extract_masked_timeseries(img, mask)

    n_zero_mean_voxels = 0
    if args.mode == "percent":
        masked_data, n_zero_mean_voxels = percent_scale_voxelwise(masked_data)

    dvars = compute_dvars_from_masked_data(masked_data)

    n_frames = masked_data.shape[1]
    valid_for_diff = np.array([0] + [1] * (n_frames - 1), dtype=int)
    valid_mask = valid_for_diff == 1

    std_dvars = np.zeros_like(dvars, dtype=float)
    std_dvars[valid_mask] = robust_standardize(dvars[valid_mask])
    std_dvars[~valid_mask] = 0.0

    n_voxels = masked_data.shape[0]

    out_df = pd.DataFrame({
        "frame_index": np.arange(n_frames, dtype=int),
        "dvars": dvars,
        "std_dvars": std_dvars,
        "valid_for_diff": valid_for_diff,
    })
    out_df.to_csv(args.out_tsv, sep="\t", index=False)

    dvars_summary = summarize_vector(dvars[valid_mask])
    std_dvars_summary = summarize_vector(std_dvars[valid_mask])

    if args.report_out is not None:
        write_report(
            path=args.report_out,
            nifti_path=args.nifti,
            mask_path=args.mask,
            mode=args.mode,
            n_frames=n_frames,
            n_voxels=n_voxels,
            n_zero_mean_voxels=n_zero_mean_voxels,
            dvars_summary=dvars_summary,
            std_dvars_summary=std_dvars_summary,
        )

    print(f"Wrote DVARS TSV: {args.out_tsv}")
    if args.report_out is not None:
        print(f"Wrote report: {args.report_out}")
    print(f"Frames processed: {n_frames}")
    print(f"Voxels used: {n_voxels}")
    if args.mode == "percent":
        print(f"Zero-mean voxels in percent mode: {n_zero_mean_voxels}")


if __name__ == "__main__":
    main()
