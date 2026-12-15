#!/usr/bin/env python3
"""
basis_optimize_flirt.py

===============================================================================
OVERVIEW
===============================================================================

This script optimizes basis-function coefficients for a synthesized fieldmap.

For each candidate coefficient vector, the script performs the following steps:

    1. Synthesize a fieldmap from:
         mean fieldmap + weighted sum of basis images

    2. Center the synthesized fieldmap inside a user-provided mask
       by subtracting its median value within that mask

    3. Run FSL FUGUE to unwarp the distorted moving image using that fieldmap

    4. Ask FUGUE to write the shift map that it actually uses

    5. Run FSL FLIRT to align the corrected moving image to a target image

    6. Score the result using one of two backends:
         A. external image-based scoring
         B. FLIRT-reported cost parsing

    7. Use an outer optimization loop to update basis weights

The purpose is to find basis coefficients that produce a fieldmap leading to
better distortion correction and better alignment to a target image.

===============================================================================
OUTPUT POLICY
===============================================================================

This consolidated version writes only downstream-relevant outputs:

- raw synthesized fieldmap
- centered fieldmap used by FUGUE
- FUGUE-generated shiftmap
- corrected image from FUGUE
- optional FLIRT matrix
- optional FLIRT output image
- best weights JSON
- optimization TSV
- summary JSON
- run log

It does NOT write a separate Python-computed shiftmap file.

===============================================================================
DEPENDENCIES
===============================================================================

Python:
- Python 3.9+
- numpy
- scipy
- nibabel

External tools:
- FSL fugue
- FSL flirt
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import multiprocessing
import re
import shutil
import subprocess
import textwrap
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import nibabel as nib
import numpy as np
from scipy.optimize import minimize


# =============================================================================
# CONSTANTS
# =============================================================================

DEFAULT_RANDOM_SEARCH_ITERS = 12
DEFAULT_SEARCH_SCALE = 0.25
DEFAULT_MAX_ITER = 50
DEFAULT_N_JOBS = 1
DEFAULT_SCORE_BINS = 64
DEFAULT_FLIRT_COST = "normmi"
DEFAULT_FLIRT_DOF = 6
DEFAULT_FLIRT_INTERP = "trilinear"
DEFAULT_OPTIMIZER = "hybrid"
DEFAULT_SCORE_METRIC = "nmi"
DEFAULT_SCORE_BACKEND = "external"


# =============================================================================
# EXCEPTIONS
# =============================================================================

class ScriptError(RuntimeError):
    """Raised for expected user-facing script failures."""
    pass


def fail(message: str) -> None:
    """Raise a ScriptError with a human-readable message."""
    raise ScriptError(message)


def utc_now_iso() -> str:
    """Return current UTC time in ISO-8601 format without microseconds."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# =============================================================================
# LOGGING
# =============================================================================

class RunLogger:
    """
    Minimal logger that writes timestamped messages to stdout and optionally
    to a log file.
    """

    def __init__(self, log_path: Optional[Path] = None, verbose: bool = True) -> None:
        self.log_path = log_path
        self.verbose = verbose
        self._fh = None

        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(log_path, "w", encoding="utf-8")

    def log(self, message: str) -> None:
        line = f"[{utc_now_iso()}] {message}"
        if self.verbose:
            print(line, flush=True)
        if self._fh is not None:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# =============================================================================
# DATA CLASSES
# =============================================================================

@dataclass
class EvalResult:
    """
    Result of evaluating one candidate coefficient vector.
    """
    score: float
    success: bool
    status: str
    message: str
    fieldmap_raw_path: Path
    fieldmap_used_path: Path
    fugue_shiftmap_path: Path
    corrected_img_path: Path
    flirt_mat_path: Path
    flirt_img_path: Path
    fieldmap_stats: Dict[str, float]
    fieldmap_median_in_mask: float
    weights: np.ndarray
    objective_value: float
    raw_metric_name: str
    raw_metric_value: float
    penalty_value: float


# =============================================================================
# FILE AND JSON HELPERS
# =============================================================================

def ensure_parent_dir(path: Path) -> None:
    """Ensure that a file's parent directory exists."""
    path.parent.mkdir(parents=True, exist_ok=True)


def copy_file(src: Path, dst: Path) -> None:
    """Copy a file while creating destination parent directories."""
    if not src.exists():
        fail(f"Cannot copy missing file: {src}")
    ensure_parent_dir(dst)
    shutil.copy2(src, dst)


def read_json(path: Path) -> Any:
    """Read and parse a JSON file."""
    if not path.exists():
        fail(f"JSON file does not exist: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        fail(f"Failed to read JSON file {path}: {e}")
    raise AssertionError("unreachable")


def write_json(path: Path, obj: Any) -> None:
    """Write a JSON object to disk."""
    ensure_parent_dir(path)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
    except Exception as e:
        fail(f"Failed to write JSON file {path}: {e}")


# =============================================================================
# ARRAY AND STATS HELPERS
# =============================================================================

def finite_mask(arr: np.ndarray) -> np.ndarray:
    """Return a boolean mask of finite values."""
    return np.isfinite(arr)


def safe_stats(arr: np.ndarray, mask: Optional[np.ndarray] = None) -> Dict[str, float]:
    """
    Compute summary statistics safely.
    """
    x = np.asarray(arr, dtype=np.float64)

    if mask is not None:
        if mask.shape != x.shape:
            fail(f"Mask shape {mask.shape} does not match array shape {x.shape}.")
        x = x[mask]
    else:
        x = x[np.isfinite(x)]

    if x.size == 0:
        return {
            "min": float("nan"),
            "max": float("nan"),
            "mean": float("nan"),
            "median": float("nan"),
            "std": float("nan"),
        }

    return {
        "min": float(np.min(x)),
        "max": float(np.max(x)),
        "mean": float(np.mean(x)),
        "median": float(np.median(x)),
        "std": float(np.std(x)),
    }


def robust_median(arr: np.ndarray, mask: np.ndarray) -> float:
    """
    Compute the median of finite values inside a mask.
    """
    if arr.shape != mask.shape:
        fail(f"Array shape {arr.shape} does not match mask shape {mask.shape}.")
    vals = np.asarray(arr, dtype=np.float64)[mask]
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        fail("No finite voxels available for median computation.")
    return float(np.median(vals))


# =============================================================================
# IMAGE SHAPE VALIDATION
# =============================================================================

def canonicalize_3d_or_4d_singleton(data: np.ndarray, label: str) -> np.ndarray:
    """
    Accept either:
    - 3D array: (X, Y, Z)
    - 4D array: (X, Y, Z, 1)

    Return a strict 3D array in both cases.
    """
    if data.ndim == 3:
        return np.asarray(data)

    if data.ndim == 4:
        if data.shape[3] != 1:
            fail(
                f"{label} has shape {data.shape}. "
                "Only 3D images or 4D images with final dimension 1 are supported."
            )
        return np.asarray(data[..., 0])

    fail(
        f"{label} has {data.ndim} dimensions with shape {data.shape}. "
        "Expected 3D or 4D with final singleton dimension."
    )
    raise AssertionError("unreachable")


# =============================================================================
# NIFTI HELPERS
# =============================================================================

def load_nifti(path: Path) -> nib.Nifti1Image:
    """Load a NIfTI image from disk."""
    if not path.exists():
        fail(f"NIfTI file does not exist: {path}")
    try:
        return nib.load(str(path))
    except Exception as e:
        fail(f"Failed to load NIfTI file {path}: {e}")
    raise AssertionError("unreachable")


def get_fdata32(img: nib.Nifti1Image) -> np.ndarray:
    """Load image data as float32."""
    return np.asarray(img.get_fdata(dtype=np.float32), dtype=np.float32)


def save_nifti_like(ref_img: nib.Nifti1Image, data: np.ndarray, out_path: Path) -> None:
    """
    Save an array as a NIfTI using affine/header copied from a reference image.
    """
    ensure_parent_dir(out_path)
    out = nib.Nifti1Image(
        np.asarray(data, dtype=np.float32),
        affine=ref_img.affine,
        header=ref_img.header.copy(),
    )
    nib.save(out, str(out_path))


# =============================================================================
# BASIS HANDLING AND FIELDMAP SYNTHESIS
# =============================================================================

def restrict_basis_array(basis_data: np.ndarray, max_basis_dim: int) -> np.ndarray:
    """
    Restrict basis data to the first max_basis_dim components.

    Accepted basis shapes:
    - 4D: (X, Y, Z, K)
    - 5D: (X, Y, Z, K, 1)
    """
    if basis_data.ndim == 4:
        k = basis_data.shape[3]
        use_k = min(k, max_basis_dim)
        return np.asarray(basis_data[..., :use_k], dtype=np.float32)

    if basis_data.ndim == 5:
        if basis_data.shape[4] != 1:
            fail(
                f"Basis image has shape {basis_data.shape}. "
                "Only 4D basis stacks or 5D stacks with final dimension 1 are supported."
            )
        squeezed = basis_data[..., 0]
        k = squeezed.shape[3]
        use_k = min(k, max_basis_dim)
        return np.asarray(squeezed[..., :use_k], dtype=np.float32)

    fail(
        f"Basis image has {basis_data.ndim} dimensions with shape {basis_data.shape}. "
        "Expected 4D or 5D with final singleton dimension."
    )
    raise AssertionError("unreachable")


def restrict_basis_image(basis_img: nib.Nifti1Image, max_basis_dim: int) -> nib.Nifti1Image:
    """Restrict a basis image to the first max_basis_dim basis volumes."""
    restricted = restrict_basis_array(get_fdata32(basis_img), max_basis_dim)
    return nib.Nifti1Image(restricted, affine=basis_img.affine, header=basis_img.header.copy())


def synthesize_fieldmap(
    mean_img: nib.Nifti1Image,
    basis_img: nib.Nifti1Image,
    weights: np.ndarray,
) -> np.ndarray:
    """
    Synthesize a fieldmap from:
        mean + sum_i weights[i] * basis[..., i]
    """
    mean_data = canonicalize_3d_or_4d_singleton(get_fdata32(mean_img), "Mean image")
    basis_data = restrict_basis_array(get_fdata32(basis_img), max_basis_dim=10**9)

    if mean_data.shape != basis_data.shape[:3]:
        fail(
            f"Mean image shape {mean_data.shape} does not match basis spatial shape "
            f"{basis_data.shape[:3]}."
        )

    weights = np.asarray(weights, dtype=np.float64)
    if weights.ndim != 1:
        fail(f"Weights must be 1D, got shape {weights.shape}.")

    n_basis = basis_data.shape[3]
    if len(weights) != n_basis:
        fail(
            f"Number of weights {len(weights)} does not match number of basis volumes {n_basis}."
        )

    fieldmap = mean_data.astype(np.float64, copy=True)
    for i in range(n_basis):
        fieldmap += weights[i] * basis_data[..., i].astype(np.float64)

    return fieldmap.astype(np.float32)


def center_fieldmap_in_mask(fieldmap: np.ndarray, mask_img: nib.Nifti1Image) -> Tuple[np.ndarray, float]:
    """
    Center the fieldmap by subtracting its median value within the mask.
    """
    mask_data = canonicalize_3d_or_4d_singleton(get_fdata32(mask_img), "Mask image")

    if fieldmap.shape != mask_data.shape:
        fail(f"Fieldmap shape {fieldmap.shape} does not match mask shape {mask_data.shape}.")

    mask = (mask_data > 0) & finite_mask(fieldmap)
    if not np.any(mask):
        fail("Mask contains no valid voxels for fieldmap centering.")

    med = robust_median(fieldmap, mask)
    centered = fieldmap.astype(np.float32) - np.float32(med)
    return centered.astype(np.float32, copy=False), float(med)

# =============================================================================
# SCORING MATH
# =============================================================================

def zscore_clip(arr: np.ndarray, mask: np.ndarray, clip: float = 4.0) -> np.ndarray:
    """
    Z-score normalize values inside a mask, then clip to a bounded range.
    """
    x = np.asarray(arr, dtype=np.float64).copy()
    vals = x[mask]
    vals = vals[np.isfinite(vals)]

    if vals.size == 0:
        fail("No finite voxels available for z-score normalization.")

    mu = float(np.mean(vals))
    sd = float(np.std(vals))

    if sd <= 0:
        return np.zeros_like(x, dtype=np.float32)

    x = (x - mu) / sd
    x = np.clip(x, -clip, clip)
    return x.astype(np.float32)


def compute_joint_histogram(a: np.ndarray, b: np.ndarray, bins: int, mask: np.ndarray) -> np.ndarray:
    """
    Compute a 2D joint histogram for two masked images.
    """
    if a.shape != b.shape or a.shape != mask.shape:
        fail(f"Joint histogram shape mismatch: a={a.shape}, b={b.shape}, mask={mask.shape}")

    av = np.asarray(a, dtype=np.float64)[mask]
    bv = np.asarray(b, dtype=np.float64)[mask]

    finite = np.isfinite(av) & np.isfinite(bv)
    av = av[finite]
    bv = bv[finite]

    if av.size == 0:
        fail("No valid voxels available for joint histogram computation.")

    a_min, a_max = float(np.min(av)), float(np.max(av))
    b_min, b_max = float(np.min(bv)), float(np.max(bv))

    if a_min == a_max:
        a_max = a_min + 1.0
    if b_min == b_max:
        b_max = b_min + 1.0

    hist2d, _, _ = np.histogram2d(
        av,
        bv,
        bins=bins,
        range=[[a_min, a_max], [b_min, b_max]],
    )
    return np.asarray(hist2d, dtype=np.float64)


def mutual_information_from_hist(hist2d: np.ndarray) -> float:
    """Compute mutual information from a joint histogram."""
    h = np.asarray(hist2d, dtype=np.float64)
    total = float(np.sum(h))
    if total <= 0:
        fail("Joint histogram sum is non-positive; cannot compute MI.")

    pxy = h / total
    px = np.sum(pxy, axis=1, keepdims=True)
    py = np.sum(pxy, axis=0, keepdims=True)

    nz = pxy > 0
    mi = np.sum(pxy[nz] * np.log(pxy[nz] / (px @ py)[nz]))
    return float(mi)


def normalized_mutual_information_from_hist(hist2d: np.ndarray) -> float:
    """Compute normalized mutual information from a joint histogram."""
    h = np.asarray(hist2d, dtype=np.float64)
    total = float(np.sum(h))
    if total <= 0:
        fail("Joint histogram sum is non-positive; cannot compute NMI.")

    pxy = h / total
    px = np.sum(pxy, axis=1)
    py = np.sum(pxy, axis=0)

    def entropy(p: np.ndarray) -> float:
        p = p[p > 0]
        if p.size == 0:
            return 0.0
        return float(-np.sum(p * np.log(p)))

    hx = entropy(px)
    hy = entropy(py)
    hxy = entropy(pxy.reshape(-1))

    if hxy <= 0:
        fail("Joint entropy is non-positive; cannot compute NMI.")

    return float((hx + hy) / hxy)


def pearson_correlation(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """Compute Pearson correlation inside a mask."""
    if a.shape != b.shape or a.shape != mask.shape:
        fail(f"Correlation shape mismatch: a={a.shape}, b={b.shape}, mask={mask.shape}")

    av = np.asarray(a, dtype=np.float64)[mask]
    bv = np.asarray(b, dtype=np.float64)[mask]

    finite = np.isfinite(av) & np.isfinite(bv)
    av = av[finite]
    bv = bv[finite]

    if av.size == 0:
        fail("No valid voxels available for correlation calculation.")

    a_std = float(np.std(av))
    b_std = float(np.std(bv))
    if a_std <= 0 or b_std <= 0:
        fail("Correlation undefined because one image is constant within the score mask.")

    return float(np.corrcoef(av, bv)[0, 1])


def build_score_mask(a: np.ndarray, b: np.ndarray, score_mask_path: Optional[Path] = None) -> np.ndarray:
    """
    Build the final score mask used for external image-based scoring.
    """
    mask = finite_mask(a) & finite_mask(b)

    if score_mask_path is not None:
        score_mask_img = load_nifti(score_mask_path)
        sm = canonicalize_3d_or_4d_singleton(get_fdata32(score_mask_img), "Score mask")
        if sm.shape != a.shape:
            fail(f"Score mask shape {sm.shape} does not match aligned/target shape {a.shape}.")
        mask &= sm > 0

    if not np.any(mask):
        fail("No valid voxels remain after applying finite-value and score mask constraints.")

    return mask


def compute_registration_score(
    aligned_img_path: Path,
    target_img_path: Path,
    score_metric: str = DEFAULT_SCORE_METRIC,
    score_mask_path: Optional[Path] = None,
    score_bins: int = DEFAULT_SCORE_BINS,
    intensity_normalize_for_mi: bool = True,
) -> float:
    """
    Compute a registration similarity score from aligned and target images.
    """
    aligned_img = load_nifti(aligned_img_path)
    target_img = load_nifti(target_img_path)

    a = canonicalize_3d_or_4d_singleton(get_fdata32(aligned_img), "Aligned image")
    b = canonicalize_3d_or_4d_singleton(get_fdata32(target_img), "Target image")

    if a.shape != b.shape:
        fail(f"Aligned image shape {a.shape} does not match target shape {b.shape} for score calculation.")

    mask = build_score_mask(a, b, score_mask_path=score_mask_path)

    metric = score_metric.strip().lower()
    if metric == "corr":
        return pearson_correlation(a, b, mask)

    if score_bins <= 1:
        fail(f"score_bins must be > 1, got {score_bins}.")

    aa = a
    bb = b
    if intensity_normalize_for_mi:
        aa = zscore_clip(aa, mask)
        bb = zscore_clip(bb, mask)

    hist2d = compute_joint_histogram(aa, bb, bins=score_bins, mask=mask)

    if metric == "mi":
        return mutual_information_from_hist(hist2d)
    if metric == "nmi":
        return normalized_mutual_information_from_hist(hist2d)

    fail(f"Unsupported score metric '{score_metric}'. Supported values: corr, mi, nmi.")
    raise AssertionError("unreachable")


# =============================================================================
# REGULARIZATION HELPERS
# =============================================================================

def l2_penalty(weights: np.ndarray, lambda_l2: float) -> float:
    """Standard L2 penalty."""
    if lambda_l2 <= 0:
        return 0.0
    w = np.asarray(weights, dtype=np.float64)
    return float(lambda_l2 * np.sum(w * w))


def bounded_weights_penalty(
    weights: np.ndarray,
    lower_bound: Optional[float],
    upper_bound: Optional[float],
    lambda_bound: float,
) -> float:
    """
    Soft quadratic penalty for violating scalar lower/upper bounds.
    """
    if lambda_bound <= 0:
        return 0.0

    w = np.asarray(weights, dtype=np.float64)
    penalty = 0.0

    if lower_bound is not None:
        below = lower_bound - w
        below = below[below > 0]
        if below.size > 0:
            penalty += float(np.sum(below * below))

    if upper_bound is not None:
        above = w - upper_bound
        above = above[above > 0]
        if above.size > 0:
            penalty += float(np.sum(above * above))

    return float(lambda_bound * penalty)


def total_objective_penalty(
    weights: np.ndarray,
    lambda_l2: float,
    lower_bound: Optional[float],
    upper_bound: Optional[float],
    lambda_bound: float,
) -> float:
    """Total regularization penalty."""
    return (
        l2_penalty(weights, lambda_l2=lambda_l2)
        + bounded_weights_penalty(
            weights,
            lower_bound=lower_bound,
            upper_bound=upper_bound,
            lambda_bound=lambda_bound,
        )
    )


# =============================================================================
# SUBPROCESS HELPERS
# =============================================================================

def shell_join(cmd: Sequence[str]) -> str:
    """Convert a command sequence into a printable shell-like string."""
    return " ".join(subprocess.list2cmdline([str(x)]) for x in cmd)


def run_command(
    cmd: Sequence[str],
    logger: Optional[RunLogger] = None,
    check: bool = True,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    """
    Run an external command while capturing stdout and stderr.
    """
    cmd = [str(x) for x in cmd]

    if logger is not None:
        logger.log(f"Running command: {shell_join(cmd)}")

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(cwd) if cwd is not None else None,
            check=False,
        )
    except FileNotFoundError:
        fail(f"Command not found on PATH: {cmd[0]}")
    except Exception as e:
        fail(f"Failed to run command {cmd[0]}: {e}")

    if logger is not None:
        if proc.stdout.strip():
            logger.log(f"{cmd[0]} stdout:\n{proc.stdout.rstrip()}")
        if proc.stderr.strip():
            logger.log(f"{cmd[0]} stderr:\n{proc.stderr.rstrip()}")

    if check and proc.returncode != 0:
        fail(
            f"Command failed with exit code {proc.returncode}: {shell_join(cmd)}\n"
            f"stdout:\n{proc.stdout}\n"
            f"stderr:\n{proc.stderr}"
        )

    return proc


# =============================================================================
# FLIRT COST PARSING
# =============================================================================

def extract_numeric_tokens(text: str) -> List[float]:
    """Extract all floating-point-like numeric tokens from a string."""
    if not text:
        return []
    matches = re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text)
    out: List[float] = []
    for m in matches:
        try:
            out.append(float(m))
        except ValueError:
            pass
    return out


def parse_flirt_cost_candidates(text: str) -> List[Tuple[str, float]]:
    """
    Parse candidate cost values from FLIRT output text.
    """
    candidates: List[Tuple[str, float]] = []
    if not text:
        return candidates

    for line in text.splitlines():
        if "cost" not in line.lower():
            continue
        nums = extract_numeric_tokens(line)
        for val in nums:
            candidates.append((line, float(val)))

    return candidates


def extract_flirt_final_cost(stdout: str, stderr: str) -> Tuple[float, List[str]]:
    """
    Attempt to extract the final FLIRT-reported cost from stdout/stderr.
    """
    all_text = "\n".join([stdout or "", stderr or ""])
    candidates = parse_flirt_cost_candidates(all_text)

    if not candidates:
        fail(
            "Could not parse any FLIRT-reported cost from stdout/stderr. "
            "If this persists, use --score-backend external."
        )

    matched_lines = [line for line, _ in candidates]
    final_cost = float(candidates[-1][1])
    return final_cost, matched_lines

# =============================================================================
# TSV LOGGING
# =============================================================================

class OptimizationTSVLogger:
    """
    Append one row per candidate evaluation.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        ensure_parent_dir(path)
        self._fh = open(path, "w", encoding="utf-8")
        self._write_header()

    def _write_header(self) -> None:
        cols = [
            "timestamp_utc",
            "score",
            "objective_value",
            "success",
            "status",
            "message",
            "raw_metric_name",
            "raw_metric_value",
            "penalty_value",
            "fieldmap_median_in_mask",
            "fieldmap_min",
            "fieldmap_max",
            "fieldmap_mean",
            "fieldmap_std",
            "weights_json",
            "fieldmap_raw_path",
            "fieldmap_used_path",
            "fugue_shiftmap_path",
            "corrected_img_path",
            "flirt_mat_path",
            "flirt_img_path",
        ]
        self._fh.write("\t".join(cols) + "\n")
        self._fh.flush()

    def log_eval(self, result: EvalResult) -> None:
        row = [
            utc_now_iso(),
            repr(float(result.score)),
            repr(float(result.objective_value)),
            "1" if result.success else "0",
            result.status.replace("\t", " ").replace("\n", " "),
            result.message.replace("\t", " ").replace("\n", " "),
            result.raw_metric_name,
            repr(float(result.raw_metric_value)),
            repr(float(result.penalty_value)),
            repr(float(result.fieldmap_median_in_mask)),
            repr(float(result.fieldmap_stats.get("min", float("nan")))),
            repr(float(result.fieldmap_stats.get("max", float("nan")))),
            repr(float(result.fieldmap_stats.get("mean", float("nan")))),
            repr(float(result.fieldmap_stats.get("std", float("nan")))),
            json.dumps([float(x) for x in result.weights.tolist()]),
            str(result.fieldmap_raw_path),
            str(result.fieldmap_used_path),
            str(result.fugue_shiftmap_path),
            str(result.corrected_img_path),
            str(result.flirt_mat_path),
            str(result.flirt_img_path),
        ]
        self._fh.write("\t".join(row) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


# =============================================================================
# WORKER EVALUATION
# =============================================================================

def _namespace_from_dict(d: Dict[str, Any]) -> argparse.Namespace:
    """Reconstruct an argparse.Namespace from a plain dictionary."""
    return argparse.Namespace(**d)


def evaluate_candidate_worker(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Worker function for evaluating one candidate coefficient vector.

    This function is written as a top-level function so it can be used safely
    with ProcessPoolExecutor.
    """
    args = _namespace_from_dict(payload["args_dict"])
    weights = np.asarray(payload["weights"], dtype=float)
    eval_id = int(payload["eval_id"])
    workdir = Path(payload["workdir"])

    mean_img = load_nifti(Path(args.mean))
    basis_img_full = load_nifti(Path(args.basis))
    mask_img = load_nifti(Path(args.mask))
    basis_img = restrict_basis_image(basis_img_full, int(args.max_basis_dim))

    prefix = workdir / f"cand_{eval_id:06d}"
    fieldmap_raw_path = prefix.with_name(prefix.name + "_fieldmap_raw.nii.gz")
    fieldmap_used_path = prefix.with_name(prefix.name + "_fieldmap_used.nii.gz")
    fugue_shiftmap_path = prefix.with_name(prefix.name + "_shiftmap_fugue.nii.gz")
    corrected_img_path = prefix.with_name(prefix.name + "_corrected.nii.gz")
    flirt_mat_path = prefix.with_name(prefix.name + "_flirt.mat")
    flirt_img_path = prefix.with_name(prefix.name + "_flirt.nii.gz")
    flirt_stdout_path = prefix.with_name(prefix.name + "_flirt_stdout.txt")
    flirt_stderr_path = prefix.with_name(prefix.name + "_flirt_stderr.txt")

    try:
        # ---------------------------------------------------------------------
        # Step 1: synthesize fieldmap from mean + weighted basis sum
        # ---------------------------------------------------------------------
        fieldmap_raw = synthesize_fieldmap(mean_img, basis_img, weights)

        # ---------------------------------------------------------------------
        # Step 2: center fieldmap inside mask
        # ---------------------------------------------------------------------
        centered_fieldmap, med = center_fieldmap_in_mask(fieldmap_raw, mask_img)

        # Compute descriptive stats for logging and QC.
        mask_data = canonicalize_3d_or_4d_singleton(get_fdata32(mask_img), "Mask image")
        mask = (mask_data > 0) & finite_mask(fieldmap_raw)
        fieldmap_stats = safe_stats(fieldmap_raw, mask)

        # Save the raw and centered fieldmaps used by this candidate.
        save_nifti_like(mean_img, fieldmap_raw, fieldmap_raw_path)
        save_nifti_like(mean_img, centered_fieldmap, fieldmap_used_path)

        # ---------------------------------------------------------------------
        # Step 3: run FUGUE
        #
        # Important:
        # We ask FUGUE to write the shift map that it actually uses, because
        # that is the downstream artifact relevant to the processing pipeline.
        # ---------------------------------------------------------------------
        fugue_cmd = [
            "fugue",
            "-i",
            str(Path(args.moving)),
            f"--loadfmap={fieldmap_used_path}",
            f"--dwell={args.dwell}",
            f"--unwarpdir={args.unwarpdir}",
            "-u",
            str(corrected_img_path),
            f"--saveshift={fugue_shiftmap_path}",
        ]
        run_command(fugue_cmd, logger=None, check=True)

        # ---------------------------------------------------------------------
        # Step 4: run FLIRT
        # ---------------------------------------------------------------------
        flirt_cmd = [
            "flirt",
            "-in",
            str(corrected_img_path),
            "-ref",
            str(Path(args.target)),
            "-omat",
            str(flirt_mat_path),
            "-out",
            str(flirt_img_path),
            "-cost",
            str(args.flirt_cost),
            "-dof",
            str(args.flirt_dof),
            "-interp",
            str(args.flirt_interp),
        ]
        flirt_proc = run_command(flirt_cmd, logger=None, check=True)

        # Save FLIRT stdout/stderr for reproducibility and debugging.
        ensure_parent_dir(flirt_stdout_path)
        with open(flirt_stdout_path, "w", encoding="utf-8") as f:
            f.write(flirt_proc.stdout or "")
        with open(flirt_stderr_path, "w", encoding="utf-8") as f:
            f.write(flirt_proc.stderr or "")

        # ---------------------------------------------------------------------
        # Step 5: regularization penalty
        # ---------------------------------------------------------------------
        penalty = total_objective_penalty(
            weights=weights,
            lambda_l2=float(args.lambda_l2),
            lower_bound=float(args.weight_lower_bound) if args.weight_lower_bound is not None else None,
            upper_bound=float(args.weight_upper_bound) if args.weight_upper_bound is not None else None,
            lambda_bound=float(args.lambda_bound),
        )

        # ---------------------------------------------------------------------
        # Step 6: obtain objective according to selected score backend
        # ---------------------------------------------------------------------
        score_backend = str(args.score_backend).strip().lower()

        if score_backend == "external":
            score_mask_path = Path(args.score_mask) if args.score_mask else None
            similarity = compute_registration_score(
                aligned_img_path=flirt_img_path,
                target_img_path=Path(args.target),
                score_metric=str(args.score_metric),
                score_mask_path=score_mask_path,
                score_bins=int(args.score_bins),
                intensity_normalize_for_mi=bool(args.intensity_normalize_for_mi),
            )

            raw_metric_name = str(args.score_metric).lower()
            raw_metric_value = float(similarity)
            objective_value = float(-similarity + penalty)
            score = float(similarity - penalty)

            message = (
                f"success; backend=external; "
                f"{raw_metric_name}={raw_metric_value:.10f}; penalty={penalty:.10f}"
            )

        elif score_backend == "flirt-reported":
            flirt_cost, matched_lines = extract_flirt_final_cost(
                stdout=flirt_proc.stdout or "",
                stderr=flirt_proc.stderr or "",
            )

            # FLIRT cost is minimized internally, so for our "score" convention
            # larger-is-better becomes negative cost minus penalty.
            raw_metric_name = "flirt_cost"
            raw_metric_value = float(flirt_cost)
            objective_value = float(flirt_cost + penalty)
            score = float(-flirt_cost - penalty)

            message = (
                f"success; backend=flirt-reported; "
                f"flirt_cost={raw_metric_value:.10f}; penalty={penalty:.10f}; "
                f"matched_lines={len(matched_lines)}"
            )

        else:
            fail(
                f"Unsupported score backend '{args.score_backend}'. "
                "Supported values: external, flirt-reported."
            )

        result = EvalResult(
            score=float(score),
            success=True,
            status="success",
            message=message,
            fieldmap_raw_path=fieldmap_raw_path,
            fieldmap_used_path=fieldmap_used_path,
            fugue_shiftmap_path=fugue_shiftmap_path,
            corrected_img_path=corrected_img_path,
            flirt_mat_path=flirt_mat_path,
            flirt_img_path=flirt_img_path,
            fieldmap_stats=fieldmap_stats,
            fieldmap_median_in_mask=float(med),
            weights=np.asarray(weights, dtype=float),
            objective_value=float(objective_value),
            raw_metric_name=raw_metric_name,
            raw_metric_value=float(raw_metric_value),
            penalty_value=float(penalty),
        )

        return {
            "ok": True,
            "result": result,
        }

    except Exception as e:
        # Construct a failed result with paths filled in as much as possible.
        failed = EvalResult(
            score=float("-inf"),
            success=False,
            status="failure",
            message=f"{type(e).__name__}: {e}",
            fieldmap_raw_path=fieldmap_raw_path,
            fieldmap_used_path=fieldmap_used_path,
            fugue_shiftmap_path=fugue_shiftmap_path,
            corrected_img_path=corrected_img_path,
            flirt_mat_path=flirt_mat_path,
            flirt_img_path=flirt_img_path,
            fieldmap_stats={
                "min": float("nan"),
                "max": float("nan"),
                "mean": float("nan"),
                "median": float("nan"),
                "std": float("nan"),
            },
            fieldmap_median_in_mask=float("nan"),
            weights=np.asarray(weights, dtype=float),
            objective_value=float("inf"),
            raw_metric_name="error",
            raw_metric_value=float("nan"),
            penalty_value=float("nan"),
        )
        return {
            "ok": False,
            "result": failed,
            "traceback": traceback.format_exc(),
        }


# =============================================================================
# OBJECTIVE RUNNER
# =============================================================================

class ObjectiveRunner:
    """
    Wrap candidate evaluation so it can be used by scipy minimizers and by
    parallel random-search batches.
    """

    def __init__(
        self,
        args: argparse.Namespace,
        workdir: Path,
        logger: RunLogger,
        tsv_logger: Optional[OptimizationTSVLogger] = None,
    ) -> None:
        self.args = args
        self.workdir = workdir
        self.logger = logger
        self.tsv_logger = tsv_logger

        self.eval_counter = 0
        self.best_result: Optional[EvalResult] = None

    def _next_eval_id(self) -> int:
        self.eval_counter += 1
        return self.eval_counter

    def evaluate_full(self, weights: np.ndarray) -> EvalResult:
        """
        Evaluate one candidate and return the full EvalResult.
        """
        eval_id = self._next_eval_id()

        payload = {
            "args_dict": vars(self.args).copy(),
            "weights": np.asarray(weights, dtype=float).tolist(),
            "eval_id": int(eval_id),
            "workdir": str(self.workdir),
        }

        out = evaluate_candidate_worker(payload)
        result: EvalResult = out["result"]

        if out.get("ok", False):
            self.logger.log(
                f"Eval {eval_id}: success; score={result.score:.10f}; "
                f"objective={result.objective_value:.10f}; "
                f"raw={result.raw_metric_name}={result.raw_metric_value:.10f}"
            )
        else:
            self.logger.log(
                f"Eval {eval_id}: failure; message={result.message}"
            )
            tb = out.get("traceback", "")
            if tb:
                self.logger.log(tb)

        if self.tsv_logger is not None:
            self.tsv_logger.log_eval(result)

        if result.success:
            if self.best_result is None or result.score > self.best_result.score:
                self.best_result = result
                self.logger.log(
                    f"New best result at eval {eval_id}: score={result.score:.10f}"
                )

        return result

    def evaluate(self, weights: np.ndarray) -> float:
        """
        Scalar objective for scipy.optimize.minimize.

        Lower is better.
        """
        result = self.evaluate_full(weights)
        return float(result.objective_value)

    def evaluate_batch_parallel(self, weight_list: Sequence[np.ndarray]) -> List[EvalResult]:
        """
        Evaluate a batch of candidates in parallel using multiple processes.
        """
        if len(weight_list) == 0:
            return []

        eval_ids = [self._next_eval_id() for _ in weight_list]
        payloads = [
            {
                "args_dict": vars(self.args).copy(),
                "weights": np.asarray(w, dtype=float).tolist(),
                "eval_id": int(eval_id),
                "workdir": str(self.workdir),
            }
            for w, eval_id in zip(weight_list, eval_ids)
        ]

        payload_by_eval_id = {
            int(payload["eval_id"]): payload for payload in payloads
        }

        max_workers = int(self.args.n_jobs)
        results_by_eval_id: Dict[int, EvalResult] = {}

        with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as ex:
            future_to_eval_id = {
                ex.submit(evaluate_candidate_worker, payload): payload["eval_id"]
                for payload in payloads
            }

            for future in concurrent.futures.as_completed(future_to_eval_id):
                eval_id = int(future_to_eval_id[future])
                payload = payload_by_eval_id[eval_id]

                try:
                    out = future.result()
                    result: EvalResult = out["result"]

                    if out.get("ok", False):
                        self.logger.log(
                            f"Eval {eval_id}: success; score={result.score:.10f}; "
                            f"objective={result.objective_value:.10f}; "
                            f"raw={result.raw_metric_name}={result.raw_metric_value:.10f}"
                        )
                    else:
                        self.logger.log(
                            f"Eval {eval_id}: failure; message={result.message}"
                        )
                        tb = out.get("traceback", "")
                        if tb:
                            self.logger.log(tb)

                except Exception as e:
                    result = EvalResult(
                        score=float("-inf"),
                        success=False,
                        status="failure",
                        message=f"FutureError: {type(e).__name__}: {e}",
                        fieldmap_raw_path=Path(""),
                        fieldmap_used_path=Path(""),
                        fugue_shiftmap_path=Path(""),
                        corrected_img_path=Path(""),
                        flirt_mat_path=Path(""),
                        flirt_img_path=Path(""),
                        fieldmap_stats={
                            "min": float("nan"),
                            "max": float("nan"),
                            "mean": float("nan"),
                            "median": float("nan"),
                            "std": float("nan"),
                        },
                        fieldmap_median_in_mask=float("nan"),
                        weights=np.asarray(payload["weights"], dtype=float),
                        objective_value=float("inf"),
                        raw_metric_name="error",
                        raw_metric_value=float("nan"),
                        penalty_value=float("nan"),
                    )
                    self.logger.log(
                        f"Eval {eval_id}: future failure; {type(e).__name__}: {e}"
                    )

                results_by_eval_id[eval_id] = result

                if self.tsv_logger is not None:
                    self.tsv_logger.log_eval(result)

                if result.success:
                    if self.best_result is None or result.score > self.best_result.score:
                        self.best_result = result
                        self.logger.log(
                            f"New best result at eval {eval_id}: score={result.score:.10f}"
                        )

        ordered_results = [results_by_eval_id[eid] for eid in eval_ids]
        return ordered_results

# =============================================================================
# INITIAL WEIGHTS LOADING
# =============================================================================

def get_initial_weights(
    init_weights_path: Optional[Path],
    n_basis: int,
) -> np.ndarray:
    """
    Return initial weights.

    If a JSON path is provided, load weights from disk.
    Otherwise return a zero vector of length n_basis.
    """
    if n_basis <= 0:
        fail(f"n_basis must be positive, got {n_basis}")

    if init_weights_path is None:
        return np.zeros(n_basis, dtype=float)

    arr = load_initial_weights(init_weights_path)

    if len(arr) != n_basis:
        fail(
            f"Initial weights length {len(arr)} does not match used basis count {n_basis}."
        )

    return arr.astype(float)


def load_initial_weights(path: Path) -> np.ndarray:
    """
    Load initial weights from JSON.

    Accepted formats:
    - {"weights": [ ... ]}
    - [ ... ]
    """
    obj = read_json(path)

    if isinstance(obj, dict):
        if "weights" not in obj:
            fail(f"Initial weights JSON object must contain key 'weights': {path}")
        vals = obj["weights"]
    elif isinstance(obj, list):
        vals = obj
    else:
        fail(
            f"Initial weights JSON must be either a list or an object with key 'weights': {path}"
        )

    try:
        arr = np.asarray(vals, dtype=float)
    except Exception as e:
        fail(f"Could not convert initial weights to float array from {path}: {e}")

    if arr.ndim != 1:
        fail(f"Initial weights must be a 1D array, got shape {arr.shape} from {path}")

    if arr.size == 0:
        fail("Initial weights array is empty.")

    if not np.all(np.isfinite(arr)):
        fail("Initial weights contain non-finite values.")

    return arr.astype(float)


# =============================================================================
# RANDOM SEARCH
# =============================================================================

def run_random_search(
    runner: ObjectiveRunner,
    x0: np.ndarray,
    n_iters: int,
    scale: float,
) -> Tuple[np.ndarray, Optional[EvalResult]]:
    """
    Run parallel random perturbation search around the current best point.

    Strategy:
    - evaluate x0 if no best result exists yet
    - for each iteration, sample n_jobs perturbations around current best
    - keep the best successful result seen so far
    """
    x0 = np.asarray(x0, dtype=float)

    if runner.best_result is None:
        runner.logger.log("Random search: evaluating initial point.")
        runner.evaluate_full(x0)

    best_x = (
        np.asarray(runner.best_result.weights, dtype=float)
        if runner.best_result is not None
        else x0.copy()
    )

    rng = np.random.default_rng(int(runner.args.random_seed))

    for it in range(int(n_iters)):
        center = (
            np.asarray(runner.best_result.weights, dtype=float)
            if runner.best_result is not None
            else best_x
        )

        batch: List[np.ndarray] = []
        n_jobs = max(1, int(runner.args.n_jobs))

        for _ in range(n_jobs):
            step = rng.normal(loc=0.0, scale=float(scale), size=center.shape)
            cand = center + step
            batch.append(cand.astype(float))

        runner.logger.log(
            f"Random search iteration {it + 1}/{n_iters}: evaluating {len(batch)} candidates."
        )

        results = runner.evaluate_batch_parallel(batch) if n_jobs > 1 else [
            runner.evaluate_full(w) for w in batch
        ]

        successful = [r for r in results if r.success]
        if successful:
            best_iter = max(successful, key=lambda r: r.score)
            if runner.best_result is not None and best_iter.score >= runner.best_result.score:
                best_x = np.asarray(best_iter.weights, dtype=float)

    return best_x, runner.best_result


# =============================================================================
# SCIPY LOCAL OPTIMIZATION
# =============================================================================

def run_local_optimizer(
    runner: ObjectiveRunner,
    x0: np.ndarray,
    method: str,
    max_iter: int,
) -> Tuple[np.ndarray, Any]:
    """
    Run scipy.optimize.minimize using a derivative-free local optimizer.
    """
    method = method.strip()

    if method not in {"Powell", "Nelder-Mead"}:
        fail(f"Unsupported local optimizer '{method}'. Use Powell or Nelder-Mead.")

    runner.logger.log(
        f"Starting local optimizer: method={method}, max_iter={max_iter}"
    )

    res = minimize(
        fun=runner.evaluate,
        x0=np.asarray(x0, dtype=float),
        method=method,
        options={
            "maxiter": int(max_iter),
            "disp": False,
        },
    )

    runner.logger.log(
        f"Local optimizer finished: success={res.success}; "
        f"status={res.status}; message={res.message}"
    )

    return np.asarray(res.x, dtype=float), res


# =============================================================================
# OUTPUT WRITING
# =============================================================================

def export_best_result(
    best: EvalResult,
    args: argparse.Namespace,
    logger: RunLogger,
) -> None:
    """
    Copy the best candidate's outputs to the requested final output paths.
    """
    copy_file(best.fieldmap_raw_path, Path(args.out_fieldmap_raw))
    logger.log(f"Wrote best raw fieldmap: {args.out_fieldmap_raw}")

    copy_file(best.fieldmap_used_path, Path(args.out_fieldmap_used))
    logger.log(f"Wrote best centered fieldmap: {args.out_fieldmap_used}")

    copy_file(best.fugue_shiftmap_path, Path(args.out_shiftmap))
    logger.log(f"Wrote best FUGUE shiftmap: {args.out_shiftmap}")

    copy_file(best.corrected_img_path, Path(args.out_corrected))
    logger.log(f"Wrote best corrected image: {args.out_corrected}")

    if args.out_flirt_mat:
        copy_file(best.flirt_mat_path, Path(args.out_flirt_mat))
        logger.log(f"Wrote best FLIRT matrix: {args.out_flirt_mat}")

    if args.out_flirt_img:
        copy_file(best.flirt_img_path, Path(args.out_flirt_img))
        logger.log(f"Wrote best FLIRT image: {args.out_flirt_img}")

    write_json(
        Path(args.out_best_weights),
        {"weights": [float(x) for x in best.weights.tolist()]},
    )
    logger.log(f"Wrote best weights JSON: {args.out_best_weights}")


def build_summary_json(
    best: EvalResult,
    args: argparse.Namespace,
    n_evals: int,
) -> Dict[str, Any]:
    """
    Build the summary JSON object written at the end of the run.
    """
    return {
        "timestamp_utc": utc_now_iso(),
        "success": bool(best.success),
        "optimizer": str(args.optimizer),
        "score_backend": str(args.score_backend),
        "score_metric": str(args.score_metric),
        "flirt_cost": str(args.flirt_cost),
        "n_evaluations": int(n_evals),
        "best_score": float(best.score),
        "best_objective_value": float(best.objective_value),
        "best_raw_metric_name": str(best.raw_metric_name),
        "best_raw_metric_value": float(best.raw_metric_value),
        "best_penalty_value": float(best.penalty_value),
        "best_fieldmap_median_in_mask": float(best.fieldmap_median_in_mask),
        "best_fieldmap_stats": {
            k: float(v) for k, v in best.fieldmap_stats.items()
        },
        "best_weights": [float(x) for x in best.weights.tolist()],
        "outputs": {
            "fieldmap_raw": str(args.out_fieldmap_raw),
            "fieldmap_used": str(args.out_fieldmap_used),
            "shiftmap": str(args.out_shiftmap),
            "corrected": str(args.out_corrected),
            "flirt_mat": str(args.out_flirt_mat) if args.out_flirt_mat else None,
            "flirt_img": str(args.out_flirt_img) if args.out_flirt_img else None,
            "best_weights_json": str(args.out_best_weights),
            "optimization_tsv": str(args.out_opt_log),
            "summary_json": str(args.out_summary_json),
            "run_log": str(args.out_run_log),
        },
        "inputs": {
            "moving": str(args.moving),
            "target": str(args.target),
            "mean": str(args.mean),
            "basis": str(args.basis),
            "mask": str(args.mask),
            "score_mask": str(args.score_mask) if args.score_mask else None,
            "init_weights": str(args.init_weights) if args.init_weights else None,
            "dwell": float(args.dwell),
            "unwarpdir": str(args.unwarpdir),
        },
        "regularization": {
            "lambda_l2": float(args.lambda_l2),
            "weight_lower_bound": (
                float(args.weight_lower_bound)
                if args.weight_lower_bound is not None
                else None
            ),
            "weight_upper_bound": (
                float(args.weight_upper_bound)
                if args.weight_upper_bound is not None
                else None
            ),
            "lambda_bound": float(args.lambda_bound),
        },
    }


# =============================================================================
# CLI
# =============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    """
    Build command-line argument parser.
    """
    p = argparse.ArgumentParser(
        prog="basis_optimize_flirt.py",
        formatter_class=argparse.RawTextHelpFormatter,
        description=textwrap.dedent(
            """
            Optimize basis coefficients for a synthesized fieldmap using:
              synthesized fieldmap -> FUGUE correction -> FLIRT alignment -> score

            Recommended multimodal default:
              --optimizer hybrid
              --score-backend external
              --score-metric nmi
              --flirt-cost normmi
            """
        ),
    )

    # Required inputs
    p.add_argument("--moving", required=True, help="Distorted moving image.")
    p.add_argument("--target", required=True, help="Target/reference image.")
    p.add_argument("--mean", required=True, help="Mean fieldmap image.")
    p.add_argument("--basis", required=True, help="Basis stack image.")
    p.add_argument("--mask", required=True, help="Mask for fieldmap centering.")
    p.add_argument(
    "--init-weights",
    default=None,
    help="Optional initial weights JSON. If omitted, zeros are used.",)

    p.add_argument("--dwell", required=True, type=float, help="Effective dwell time in seconds.")
    p.add_argument("--unwarpdir", required=True, help="FUGUE unwarp direction, e.g. x, x-, y, y-, z, z-.")

    # Optimization controls
    p.add_argument("--optimizer", default=DEFAULT_OPTIMIZER,
                   choices=["Powell", "Nelder-Mead", "random-search", "hybrid"],
                   help="Outer optimization method.")
    p.add_argument("--max-iter", type=int, default=DEFAULT_MAX_ITER,
                   help="Maximum iterations for local optimizer.")
    p.add_argument("--random-search-iters", type=int, default=DEFAULT_RANDOM_SEARCH_ITERS,
                   help="Number of random-search iterations.")
    p.add_argument("--search-scale", type=float, default=DEFAULT_SEARCH_SCALE,
                   help="Gaussian perturbation scale for random search.")
    p.add_argument("--n-jobs", type=int, default=DEFAULT_N_JOBS,
                   help="Number of worker processes for parallel evaluation.")
    p.add_argument("--random-seed", type=int, default=0,
                   help="Random seed for reproducibility.")

    # Scoring
    p.add_argument("--score-backend", default=DEFAULT_SCORE_BACKEND,
                   choices=["external", "flirt-reported"],
                   help="How to obtain scalar objective.")
    p.add_argument("--score-metric", default=DEFAULT_SCORE_METRIC,
                   choices=["corr", "mi", "nmi"],
                   help="External score metric.")
    p.add_argument("--score-mask", default=None,
                   help="Optional mask for external score computation.")
    p.add_argument("--score-bins", type=int, default=DEFAULT_SCORE_BINS,
                   help="Histogram bins for MI/NMI.")
    p.add_argument("--intensity-normalize-for-mi", action="store_true",
                   default=False,
                   help="Z-score and clip intensities before MI/NMI.")
    p.add_argument("--flirt-cost", default=DEFAULT_FLIRT_COST,
                   help="FLIRT cost function, e.g. normmi, mutualinfo, corratio.")
    p.add_argument("--flirt-dof", type=int, default=DEFAULT_FLIRT_DOF,
                   help="FLIRT degrees of freedom.")
    p.add_argument("--flirt-interp", default=DEFAULT_FLIRT_INTERP,
                   help="FLIRT interpolation mode.")

    # Regularization
    p.add_argument("--lambda-l2", type=float, default=0.0,
                   help="L2 penalty weight.")
    p.add_argument("--weight-lower-bound", type=float, default=None,
                   help="Soft lower bound for all weights.")
    p.add_argument("--weight-upper-bound", type=float, default=None,
                   help="Soft upper bound for all weights.")
    p.add_argument("--lambda-bound", type=float, default=0.0,
                   help="Penalty strength for bound violations.")

    # Basis dimensionality
    p.add_argument("--max-basis-dim", type=int, default=10**9,
                   help="Maximum number of basis volumes to use.")

    # Working directory
    p.add_argument("--workdir", required=True,
                   help="Working directory for candidate intermediate files.")

    # Outputs
    p.add_argument("--out-fieldmap-raw", required=True,
                   help="Best synthesized raw fieldmap.")
    p.add_argument("--out-fieldmap-used", required=True,
                   help="Best centered fieldmap actually used by FUGUE.")
    p.add_argument("--out-shiftmap", required=True,
                   help="Best FUGUE-generated shiftmap.")
    p.add_argument("--out-corrected", required=True,
                   help="Best corrected image from FUGUE.")
    p.add_argument("--out-best-weights", required=True,
                   help="Best weights JSON.")
    p.add_argument("--out-opt-log", required=True,
                   help="Optimization TSV log.")
    p.add_argument("--out-summary-json", required=True,
                   help="Summary JSON.")
    p.add_argument("--out-run-log", required=True,
                   help="Run log text file.")
    p.add_argument("--out-flirt-mat", default=None,
                   help="Optional best FLIRT matrix output.")
    p.add_argument("--out-flirt-img", default=None,
                   help="Optional best FLIRT output image.")

    # Misc
    p.add_argument("--quiet", action="store_true",
                   help="Reduce stdout logging.")

    return p


# =============================================================================
# VALIDATION
# =============================================================================

def validate_args(args: argparse.Namespace) -> None:
    """
    Validate user arguments before running expensive computation.
    """
    for attr in ["moving", "target", "mean", "basis", "mask"]:
        path = Path(getattr(args, attr))
        if not path.exists():
            fail(f"Required input does not exist: --{attr} {path}")

    if args.init_weights is not None and not Path(args.init_weights).exists():
        fail(f"Initial weights file does not exist: {args.init_weights}")

    if args.score_mask is not None and not Path(args.score_mask).exists():
        fail(f"Score mask does not exist: {args.score_mask}")


    if args.dwell <= 0:
        fail(f"--dwell must be positive, got {args.dwell}")

    if args.max_iter <= 0:
        fail(f"--max-iter must be positive, got {args.max_iter}")

    if args.random_search_iters < 0:
        fail(f"--random-search-iters must be >= 0, got {args.random_search_iters}")

    if args.search_scale < 0:
        fail(f"--search-scale must be >= 0, got {args.search_scale}")

    if args.n_jobs <= 0:
        fail(f"--n-jobs must be >= 1, got {args.n_jobs}")

    if args.score_bins <= 1:
        fail(f"--score-bins must be > 1, got {args.score_bins}")

    if args.lambda_l2 < 0:
        fail(f"--lambda-l2 must be >= 0, got {args.lambda_l2}")

    if args.lambda_bound < 0:
        fail(f"--lambda-bound must be >= 0, got {args.lambda_bound}")

    valid_unwarp = {"x", "x-", "y", "y-", "z", "z-"}
    if args.unwarpdir not in valid_unwarp:
        fail(
            f"--unwarpdir must be one of {sorted(valid_unwarp)}, got {args.unwarpdir}"
        )

    if args.weight_lower_bound is not None and args.weight_upper_bound is not None:
        if args.weight_lower_bound > args.weight_upper_bound:
            fail(
                "--weight-lower-bound cannot be greater than --weight-upper-bound"
            )

    args.n_jobs = min(int(args.n_jobs), multiprocessing.cpu_count())


# =============================================================================
# MAIN
# =============================================================================

def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    validate_args(args)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    logger = RunLogger(
        log_path=Path(args.out_run_log),
        verbose=not bool(args.quiet),
    )
    tsv_logger = OptimizationTSVLogger(Path(args.out_opt_log))

    try:
        logger.log("Starting basis coefficient optimization.")
        logger.log(f"Working directory: {workdir}")

        basis_img = load_nifti(Path(args.basis))
        basis_data = restrict_basis_array(get_fdata32(basis_img), int(args.max_basis_dim))
        n_basis = int(basis_data.shape[3])
        logger.log(f"Using {n_basis} basis volumes.")

        x0 = get_initial_weights(
            Path(args.init_weights) if args.init_weights is not None else None,
            n_basis=n_basis,
        )

        if args.init_weights is None:
            logger.log(
                f"No --init-weights provided; using zero initialization of length {n_basis}."
            )
        else:
            logger.log(f"Loaded initial weights with length {len(x0)}.")


        runner = ObjectiveRunner(
            args=args,
            workdir=workdir,
            logger=logger,
            tsv_logger=tsv_logger,
        )

        optimizer = str(args.optimizer)

        if optimizer == "random-search":
            best_x, _ = run_random_search(
                runner=runner,
                x0=x0,
                n_iters=int(args.random_search_iters),
                scale=float(args.search_scale),
            )

        elif optimizer == "hybrid":
            best_x, _ = run_random_search(
                runner=runner,
                x0=x0,
                n_iters=int(args.random_search_iters),
                scale=float(args.search_scale),
            )

            start_x = (
                np.asarray(runner.best_result.weights, dtype=float)
                if runner.best_result is not None
                else best_x
            )

            best_x, _ = run_local_optimizer(
                runner=runner,
                x0=start_x,
                method="Powell",
                max_iter=int(args.max_iter),
            )

        elif optimizer in {"Powell", "Nelder-Mead"}:
            best_x, _ = run_local_optimizer(
                runner=runner,
                x0=x0,
                method=optimizer,
                max_iter=int(args.max_iter),
            )

        else:
            fail(f"Unsupported optimizer: {optimizer}")

        # Ensure the final point itself has been evaluated and logged.
        final_result = runner.evaluate_full(best_x)

        best = runner.best_result
        if best is None or not best.success:
            if final_result.success:
                best = final_result
            else:
                fail("No successful candidate evaluation was produced.")

        export_best_result(best, args=args, logger=logger)

        summary = build_summary_json(
            best=best,
            args=args,
            n_evals=int(runner.eval_counter),
        )
        write_json(Path(args.out_summary_json), summary)
        logger.log(f"Wrote summary JSON: {args.out_summary_json}")
        logger.log("Optimization completed successfully.")
        return 0

    except ScriptError as e:
        logger.log(f"ERROR: {e}")
        return 2

    except Exception as e:
        logger.log(f"UNEXPECTED ERROR: {type(e).__name__}: {e}")
        logger.log(traceback.format_exc())
        return 3

    finally:
        tsv_logger.close()
        logger.close()


if __name__ == "__main__":
    raise SystemExit(main())