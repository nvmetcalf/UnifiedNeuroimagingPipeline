#!/usr/bin/env python3
"""
mcflirt_brain_geometry_fd_from_mats.py

Compute brain-geometry-based framewise displacement in millimeters using
MCFLIRT per-frame transformation matrices from the -mats output.

This script uses:
1. A directory of MCFLIRT per-frame 4x4 transformation matrices
2. The 4D NIfTI image used by MCFLIRT
3. A brain mask NIfTI in the same space
4. Optionally, an MCFLIRT .par file for conventional Power-style FD comparison

For each consecutive frame pair, the script computes the relative transform:

    Delta_t = T_t @ inv T_t_minus_1

It then applies that relative transform to all brain-mask voxel centers in
world coordinates in millimeters and computes displacement statistics.

Primary output:
    brain_rms_fd_mm

This is the RMS displacement across all mask points for each frame pair.

References:
- Jenkinson M, Bannister P, Brady M, Smith S. Improved optimization for the
  robust and accurate linear registration and motion correction of brain images.
  NeuroImage. 2002;17(2):825-841.
- Power JD, Barnes KA, Snyder AZ, Schlaggar BL, Petersen SE. Spurious but
  systematic correlations in functional connectivity MRI networks arise from
  subject motion. NeuroImage. 2012;59(3):2142-2154.
- Friston KJ, Williams S, Howard R, Frackowiak RSJ, Turner R. Movement-related
  effects in fMRI time-series. Magn Reson Med. 1996;35(3):346-355.

> QC metric interpretation guide
>
> brain_rms_fd_mm:
>   Primary recommended metric. Typical whole-brain frame-to-frame motion in mm.
>
> brain_mean_fd_mm:
>   Mean displacement across all brain-mask points.
>
> brain_median_fd_mm:
>   Median displacement across all brain-mask points. More robust to extremes.
>
> brain_p95_fd_mm:
>   95th percentile displacement across all brain-mask points. Near-worst-case
>   displacement within the brain.
>
> brain_max_fd_mm:
>   Maximum displacement across all brain-mask points. Sensitive to extremes.
>
> power_fd_mm:
>   Conventional parameter-difference FD for literature comparability. Only
>   available if a .par file is provided.
>
> n_frames_above_threshold:
>   Number of frames exceeding the QC threshold.
>
> percent_frames_above_threshold:
>   Percentage of frames exceeding the QC threshold.
"""

import argparse
import os
import re
import sys
from typing import Dict, List, Optional, Tuple

import nibabel as nib
import numpy as np


def build_usage_text() -> str:
    """
    Return a detailed usage/help message shown when the script is run
    with no arguments.
    """
    return """
mcflirt_brain_geometry_fd_from_mats.py

Purpose
-------
Compute brain-geometry-based framewise displacement in millimeters from:
- an MCFLIRT -mats directory
- the 4D NIfTI used by MCFLIRT
- a brain mask NIfTI in the same space
- optionally an MCFLIRT .par file for conventional FD comparison

Required inputs
---------------
--mat-dir    Directory containing MCFLIRT per-frame 4x4 matrices
--nifti      Path to 4D NIfTI used by MCFLIRT
--mask       Path to brain mask NIfTI in the same space
--fd-out     Output text file for per-frame displacement metrics
--qc-out     Output text file for QC summary metrics

Optional inputs
---------------
--par              Optional MCFLIRT .par file for Power-style FD comparison
--mask-threshold   Threshold for binarizing a non-binary mask
                   default: 0.5
--fd-threshold     Threshold in mm for counting high-motion frames
                   default: 0.2
--power-radius     Radius in mm for conventional Power-style FD
                   default: 50.0

Example
-------
python mcflirt_brain_geometry_fd_from_mats.py \\
  --mat-dir mats_dir \\
  --nifti bold.nii.gz \\
  --mask mean_brain_mask.nii.gz \\
  --fd-out brain_fd.txt \\
  --qc-out brain_fd_qc.txt \\
  --par motion.par

Metric interpretation
---------------------
brain_rms_fd_mm
  Primary recommended metric. RMS displacement over all brain-mask points.

brain_mean_fd_mm
  Mean displacement over all brain-mask points.

brain_median_fd_mm
  Median displacement over all brain-mask points.

brain_p95_fd_mm
  95th percentile displacement over all brain-mask points.

brain_max_fd_mm
  Maximum displacement over all brain-mask points.

power_fd_mm
  Conventional parameter-difference FD. Only written if --par is provided.

QC summary interpretation
-------------------------
mean_fd_mm
  Average value of the selected framewise metric across the run.

median_fd_mm
  Median value across the run.

std_fd_mm
  Variability across the run.

p95_fd_mm and p99_fd_mm
  Upper-tail motion summaries.

n_frames_above_threshold
  Number of frames exceeding the threshold.

percent_frames_above_threshold
  Percentage of frames exceeding the threshold.

Notes
-----
- This script uses the actual MCFLIRT matrices rather than reconstructing
  transforms from Euler parameters.
- The mask and NIfTI must be in the same space.
- Matrix files are sorted by the last integer in the filename.
""".strip()


def parse_args():
    """
    Parse command-line arguments.
    """
    if len(sys.argv) == 1:
        print(build_usage_text())
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description=(
            "Compute brain-geometry-based framewise displacement from MCFLIRT "
            "per-frame matrices, a 4D NIfTI, and a brain mask."
        )
    )

    parser.add_argument(
        "--mat-dir",
        required=True,
        help="Directory containing MCFLIRT per-frame 4x4 matrices."
    )
    parser.add_argument(
        "--nifti",
        required=True,
        help="Path to the 4D NIfTI image used by MCFLIRT."
    )
    parser.add_argument(
        "--mask",
        required=True,
        help="Path to a brain mask NIfTI in the same space as the 4D image."
    )
    parser.add_argument(
        "--fd-out",
        required=True,
        help="Output text file containing per-frame displacement metrics."
    )
    parser.add_argument(
        "--qc-out",
        required=True,
        help="Output text file containing QC summary metrics."
    )
    parser.add_argument(
        "--par",
        required=False,
        default=None,
        help="Optional MCFLIRT .par file for conventional Power-style FD comparison."
    )
    parser.add_argument(
        "--mask-threshold",
        type=float,
        default=0.5,
        help="Threshold used to binarize the mask if needed. Default: 0.5"
    )
    parser.add_argument(
        "--fd-threshold",
        type=float,
        default=0.2,
        help="Threshold in mm used to count high-motion frames. Default: 0.2"
    )
    parser.add_argument(
        "--power-radius",
        type=float,
        default=50.0,
        help="Radius in mm for Power-style FD rotational conversion. Default: 50.0"
    )

    return parser.parse_args()


def extract_last_integer(text: str) -> int:
    """
    Extract the last integer from a filename for sorting.

    Parameters
    ----------
    text : str
        Input filename.

    Returns
    -------
    int
        Last integer found, or -1 if none found.
    """
    matches = re.findall(r"\d+", text)
    if not matches:
        return -1
    return int(matches[-1])


def list_matrix_files(mat_dir: str) -> List[str]:
    """
    List and sort matrix files in the given directory.

    Sorting is based on the last integer appearing in the filename.

    Parameters
    ----------
    mat_dir : str
        Directory containing matrix files.

    Returns
    -------
    List[str]
        Sorted list of matrix file paths.
    """
    if not os.path.isdir(mat_dir):
        raise ValueError(f"Matrix directory does not exist: {mat_dir}")

    files = []
    for name in os.listdir(mat_dir):
        path = os.path.join(mat_dir, name)
        if os.path.isfile(path):
            files.append(path)

    if not files:
        raise ValueError(f"No files found in matrix directory: {mat_dir}")

    files.sort(key=lambda p: (extract_last_integer(os.path.basename(p)), os.path.basename(p)))
    return files


def load_matrix_file(path: str) -> np.ndarray:
    """
    Load one 4x4 matrix from a text file.

    Parameters
    ----------
    path : str
        Path to matrix file.

    Returns
    -------
    np.ndarray
        4x4 matrix.

    Raises
    ------
    ValueError
        If the file does not contain a valid 4x4 matrix.
    """
    try:
        mat = np.loadtxt(path)
    except Exception as exc:
        raise ValueError(f"Could not read matrix file: {path}\n{exc}")

    if mat.shape != (4, 4):
        raise ValueError(f"Matrix file is not 4x4: {path}, found shape {mat.shape}")

    return mat.astype(float)


def load_all_matrices(mat_dir: str) -> Tuple[List[str], List[np.ndarray]]:
    """
    Load all matrix files from a directory.

    Parameters
    ----------
    mat_dir : str
        Directory containing per-frame matrix files.

    Returns
    -------
    tuple
        file_paths, matrices
    """
    file_paths = list_matrix_files(mat_dir)
    matrices = [load_matrix_file(path) for path in file_paths]
    return file_paths, matrices


def load_par_file(par_path: str) -> np.ndarray:
    """
    Load an MCFLIRT .par file.

    Parameters
    ----------
    par_path : str
        Path to .par file.

    Returns
    -------
    np.ndarray
        Array of shape n_frames x 6.
    """
    try:
        data = np.loadtxt(par_path)
    except Exception as exc:
        raise ValueError(f"Could not read .par file: {par_path}\n{exc}")

    if data.ndim == 1:
        data = data.reshape(1, -1)

    if data.shape[1] != 6:
        raise ValueError(f"Expected 6 columns in .par file, found {data.shape[1]}")

    return data


def load_nifti_and_mask(nifti_path: str, mask_path: str, mask_threshold: float):
    """
    Load the 4D NIfTI and brain mask, validate compatibility, and return
    mask voxel centers in world coordinates in millimeters.

    Parameters
    ----------
    nifti_path : str
        Path to 4D NIfTI.
    mask_path : str
        Path to 3D mask NIfTI.
    mask_threshold : float
        Threshold for binarizing the mask.

    Returns
    -------
    tuple
        nifti_img, mask_img, world_points_mm, n_mask_voxels, voxel_sizes_mm
    """
    nifti_img = nib.load(nifti_path)
    mask_img = nib.load(mask_path)

    if len(nifti_img.shape) != 4:
        raise ValueError(f"Expected 4D NIfTI, found shape {nifti_img.shape}")

    mask_data = mask_img.get_fdata()
    if mask_data.ndim != 3:
        raise ValueError(f"Expected 3D mask, found shape {mask_data.shape}")

    if nifti_img.shape[:3] != mask_data.shape:
        raise ValueError(
            "Mask dimensions do not match NIfTI spatial dimensions.\n"
            f"NIfTI spatial shape: {nifti_img.shape[:3]}\n"
            f"Mask shape: {mask_data.shape}"
        )

    if not np.allclose(nifti_img.affine, mask_img.affine, atol=1e-5):
        raise ValueError(
            "Mask affine does not match NIfTI affine. "
            "The mask must be in the same space as the NIfTI."
        )

    mask_binary = mask_data > mask_threshold
    n_mask_voxels = int(np.count_nonzero(mask_binary))
    if n_mask_voxels == 0:
        raise ValueError("Mask contains no voxels above threshold.")

    ijk = np.argwhere(mask_binary)
    ijk_h = np.column_stack([ijk, np.ones(ijk.shape[0])])
    world_h = (nifti_img.affine @ ijk_h.T).T
    world_points_mm = world_h[:, :3]

    voxel_sizes_mm = nifti_img.header.get_zooms()[:3]

    return nifti_img, mask_img, world_points_mm, n_mask_voxels, voxel_sizes_mm


def relative_transform(T_current: np.ndarray, T_previous: np.ndarray) -> np.ndarray:
    """
    Compute relative transform between consecutive frames.

    Parameters
    ----------
    T_current : np.ndarray
        4x4 transform for current frame.
    T_previous : np.ndarray
        4x4 transform for previous frame.

    Returns
    -------
    np.ndarray
        4x4 relative transform.
    """
    return T_current @ np.linalg.inv(T_previous)


def point_displacement_stats(delta_T: np.ndarray, points_mm: np.ndarray):
    """
    Compute displacement statistics over a set of points under a rigid transform.

    Parameters
    ----------
    delta_T : np.ndarray
        4x4 relative transform.
    points_mm : np.ndarray
        n_points x 3 array of world coordinates in mm.

    Returns
    -------
    tuple
        rms, mean, median, p95, max displacement in mm.
    """
    R = delta_T[:3, :3]
    d = delta_T[:3, 3]

    transformed = (R @ points_mm.T).T + d
    displacements = np.linalg.norm(transformed - points_mm, axis=1)

    rms = float(np.sqrt(np.mean(displacements ** 2)))
    mean = float(np.mean(displacements))
    median = float(np.median(displacements))
    p95 = float(np.percentile(displacements, 95))
    max_disp = float(np.max(displacements))

    return rms, mean, median, p95, max_disp


def power_fd_from_parameters(data: np.ndarray, radius: float = 50.0) -> np.ndarray:
    """
    Compute conventional Power-style FD from .par parameter differences.

    Parameters
    ----------
    data : np.ndarray
        n_frames x 6 motion parameter array.
    radius : float
        Radius in mm used to convert rotation to arc length.

    Returns
    -------
    np.ndarray
        Per-frame Power-style FD.
    """
    n_frames = data.shape[0]
    fd = np.zeros(n_frames, dtype=float)

    diffs = np.diff(data, axis=0)
    rot_diffs = np.abs(diffs[:, 0:3])
    trans_diffs = np.abs(diffs[:, 3:6])

    fd[1:] = np.sum(trans_diffs, axis=1) + radius * np.sum(rot_diffs, axis=1)
    return fd


def summarize_metric(fd: np.ndarray, threshold: float) -> Dict[str, float]:
    """
    Summarize a per-frame metric vector.

    Parameters
    ----------
    fd : np.ndarray
        Per-frame metric values.
    threshold : float
        Threshold for high-motion counting.

    Returns
    -------
    dict
        Summary statistics.
    """
    return {
        "n_frames": int(fd.size),
        "mean_fd_mm": float(np.mean(fd)),
        "median_fd_mm": float(np.median(fd)),
        "std_fd_mm": float(np.std(fd, ddof=0)),
        "min_fd_mm": float(np.min(fd)),
        "max_fd_mm": float(np.max(fd)),
        "p95_fd_mm": float(np.percentile(fd, 95)),
        "p99_fd_mm": float(np.percentile(fd, 99)),
        "n_frames_above_threshold": int(np.sum(fd > threshold)),
        "percent_frames_above_threshold": float(100.0 * np.mean(fd > threshold)),
    }


def write_per_frame_output(
    output_path: str,
    brain_rms_fd: np.ndarray,
    brain_mean_fd: np.ndarray,
    brain_median_fd: np.ndarray,
    brain_p95_fd: np.ndarray,
    brain_max_fd: np.ndarray,
    power_fd: Optional[np.ndarray] = None
):
    """
    Write per-frame metrics to a tab-delimited text file.

    Parameters
    ----------
    output_path : str
        Output file path.
    brain_* : np.ndarray
        Per-frame brain-geometry displacement metrics.
    power_fd : Optional[np.ndarray]
        Optional Power-style FD vector.
    """
    columns = [
        np.arange(brain_rms_fd.size),
        brain_rms_fd,
        brain_mean_fd,
        brain_median_fd,
        brain_p95_fd,
        brain_max_fd,
    ]
    header_parts = [
        "frame_index",
        "brain_rms_fd_mm",
        "brain_mean_fd_mm",
        "brain_median_fd_mm",
        "brain_p95_fd_mm",
        "brain_max_fd_mm",
    ]

    if power_fd is not None:
        columns.append(power_fd)
        header_parts.append("power_fd_mm")

    out = np.column_stack(columns)
    header = "\t".join(header_parts)

    fmt = ["%d"] + ["%.6f"] * (out.shape[1] - 1)

    np.savetxt(
        output_path,
        out,
        fmt=fmt,
        delimiter="\t",
        header=header,
        comments=""
    )


def write_qc_summary(
    output_path: str,
    mat_dir: str,
    matrix_files: List[str],
    nifti_path: str,
    mask_path: str,
    par_path: Optional[str],
    mask_threshold: float,
    fd_threshold: float,
    power_radius: float,
    n_frames: int,
    n_mask_voxels: int,
    voxel_sizes_mm: Tuple[float, float, float],
    brain_rms_metrics: Dict[str, float],
    brain_mean_metrics: Dict[str, float],
    brain_median_metrics: Dict[str, float],
    brain_p95_metrics: Dict[str, float],
    brain_max_metrics: Dict[str, float],
    power_metrics: Optional[Dict[str, float]] = None
):
    """
    Write a human-readable QC summary text file.
    """
    lines = []
    lines.append("Brain-Geometry-Based Framewise Displacement QC Summary")
    lines.append("=" * 72)
    lines.append("")
    lines.append("Inputs")
    lines.append("-" * 72)
    lines.append(f"MCFLIRT matrix directory: {mat_dir}")
    lines.append(f"Number of matrix files: {len(matrix_files)}")
    if matrix_files:
        lines.append(f"First matrix file: {matrix_files[0]}")
        lines.append(f"Last matrix file: {matrix_files[-1]}")
    lines.append(f"4D NIfTI file: {nifti_path}")
    lines.append(f"Brain mask file: {mask_path}")
    lines.append(f"Optional .par file: {par_path if par_path is not None else 'not provided'}")
    lines.append(f"Mask threshold: {mask_threshold}")
    lines.append(f"FD threshold in mm: {fd_threshold}")
    lines.append(f"Power-style FD radius in mm: {power_radius}")
    lines.append(f"Number of frames: {n_frames}")
    lines.append(f"Number of mask voxels: {n_mask_voxels}")
    lines.append(
        f"Voxel sizes in mm: x={voxel_sizes_mm[0]:.4f}, "
        f"y={voxel_sizes_mm[1]:.4f}, z={voxel_sizes_mm[2]:.4f}"
    )
    lines.append("")
    lines.append("Metric interpretation")
    lines.append("-" * 72)
    lines.append("brain_rms_fd_mm: primary recommended metric")
    lines.append("brain_mean_fd_mm: mean displacement across mask points")
    lines.append("brain_median_fd_mm: median displacement across mask points")
    lines.append("brain_p95_fd_mm: 95th percentile displacement across mask points")
    lines.append("brain_max_fd_mm: maximum displacement across mask points")
    if power_metrics is not None:
        lines.append("power_fd_mm: conventional parameter-difference FD")
    lines.append("")
    lines.append("Summary metrics interpretation")
    lines.append("-" * 72)
    lines.append("mean_fd_mm: average across run")
    lines.append("median_fd_mm: median across run")
    lines.append("std_fd_mm: variability across run")
    lines.append("p95_fd_mm and p99_fd_mm: upper-tail motion summaries")
    lines.append("n_frames_above_threshold: number of high-motion frames")
    lines.append("percent_frames_above_threshold: percentage of high-motion frames")
    lines.append("")

    metric_sections = [
        ("brain_rms_fd_mm", brain_rms_metrics),
        ("brain_mean_fd_mm", brain_mean_metrics),
        ("brain_median_fd_mm", brain_median_metrics),
        ("brain_p95_fd_mm", brain_p95_metrics),
        ("brain_max_fd_mm", brain_max_metrics),
    ]

    if power_metrics is not None:
        metric_sections.append(("power_fd_mm", power_metrics))

    for title, metrics in metric_sections:
        lines.append(title)
        lines.append("-" * 72)
        for key, value in metrics.items():
            lines.append(f"{key}: {value}")
        lines.append("")

    lines.append("Method notes")
    lines.append("-" * 72)
    lines.append(
        "Relative motion is computed from consecutive MCFLIRT matrices as "
        "Delta_t = T_t @ inv T_t_minus_1."
    )
    lines.append(
        "Displacement is evaluated over actual brain-mask voxel centers in "
        "world coordinates in millimeters."
    )
    lines.append(
        "This is generally more physically meaningful than direct subtraction "
        "of motion parameters."
    )
    if power_metrics is not None:
        lines.append(
            "Power-style FD is included only as a secondary comparability metric."
        )
    lines.append("")
    lines.append("References")
    lines.append("-" * 72)
    lines.append(
        "Jenkinson M, Bannister P, Brady M, Smith S. NeuroImage. 2002;17(2):825-841."
    )
    lines.append(
        "Power JD, Barnes KA, Snyder AZ, Schlaggar BL, Petersen SE. "
        "NeuroImage. 2012;59(3):2142-2154."
    )
    lines.append(
        "Friston KJ, Williams S, Howard R, Frackowiak RSJ, Turner R. "
        "Magn Reson Med. 1996;35(3):346-355."
    )

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        f.write("\n")


def main():
    """
    Main program.
    """
    args = parse_args()

    matrix_files, transforms = load_all_matrices(args.mat_dir)
    n_frames = len(transforms)

    if n_frames < 2:
        raise ValueError("At least 2 matrix files are required.")

    nifti_img, mask_img, mask_points_mm, n_mask_voxels, voxel_sizes_mm = load_nifti_and_mask(
        args.nifti,
        args.mask,
        args.mask_threshold
    )

    nifti_n_frames = nifti_img.shape[3]
    if nifti_n_frames != n_frames:
        raise ValueError(
            "Mismatch between number of matrix files and NIfTI frames.\n"
            f"Matrix files: {n_frames}\n"
            f"NIfTI frames: {nifti_n_frames}"
        )

    power_fd = None
    power_metrics = None
    if args.par is not None:
        motion = load_par_file(args.par)
        if motion.shape[0] != n_frames:
            raise ValueError(
                "Mismatch between .par frames and matrix files.\n"
                f".par frames: {motion.shape[0]}\n"
                f"Matrix files: {n_frames}"
            )
        power_fd = power_fd_from_parameters(motion, radius=args.power_radius)

    brain_rms_fd = np.zeros(n_frames, dtype=float)
    brain_mean_fd = np.zeros(n_frames, dtype=float)
    brain_median_fd = np.zeros(n_frames, dtype=float)
    brain_p95_fd = np.zeros(n_frames, dtype=float)
    brain_max_fd = np.zeros(n_frames, dtype=float)

    for t in range(1, n_frames):
        delta = relative_transform(transforms[t], transforms[t - 1])
        rms, mean, median, p95, max_disp = point_displacement_stats(delta, mask_points_mm)

        brain_rms_fd[t] = rms
        brain_mean_fd[t] = mean
        brain_median_fd[t] = median
        brain_p95_fd[t] = p95
        brain_max_fd[t] = max_disp

    write_per_frame_output(
        output_path=args.fd_out,
        brain_rms_fd=brain_rms_fd,
        brain_mean_fd=brain_mean_fd,
        brain_median_fd=brain_median_fd,
        brain_p95_fd=brain_p95_fd,
        brain_max_fd=brain_max_fd,
        power_fd=power_fd
    )

    brain_rms_metrics = summarize_metric(brain_rms_fd, threshold=args.fd_threshold)
    brain_mean_metrics = summarize_metric(brain_mean_fd, threshold=args.fd_threshold)
    brain_median_metrics = summarize_metric(brain_median_fd, threshold=args.fd_threshold)
    brain_p95_metrics = summarize_metric(brain_p95_fd, threshold=args.fd_threshold)
    brain_max_metrics = summarize_metric(brain_max_fd, threshold=args.fd_threshold)

    if power_fd is not None:
        power_metrics = summarize_metric(power_fd, threshold=args.fd_threshold)

    write_qc_summary(
        output_path=args.qc_out,
        mat_dir=args.mat_dir,
        matrix_files=matrix_files,
        nifti_path=args.nifti,
        mask_path=args.mask,
        par_path=args.par,
        mask_threshold=args.mask_threshold,
        fd_threshold=args.fd_threshold,
        power_radius=args.power_radius,
        n_frames=n_frames,
        n_mask_voxels=n_mask_voxels,
        voxel_sizes_mm=voxel_sizes_mm,
        brain_rms_metrics=brain_rms_metrics,
        brain_mean_metrics=brain_mean_metrics,
        brain_median_metrics=brain_median_metrics,
        brain_p95_metrics=brain_p95_metrics,
        brain_max_metrics=brain_max_metrics,
        power_metrics=power_metrics
    )

    print(f"Wrote per-frame displacement file: {args.fd_out}")
    print(f"Wrote QC summary file: {args.qc_out}")


if __name__ == "__main__":
    main()