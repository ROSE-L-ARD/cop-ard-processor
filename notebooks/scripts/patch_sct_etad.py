#!/usr/bin/env python3
"""Patch Aresys SCT in the active qualification venv to fix ETAD burst selection.

Workaround for legacy Aresys SCT (commit f96caa3), where TOPS overlap targets
inherit the first burst returned by s1etad and merge only on target_name.
"""

from __future__ import annotations

import argparse
import importlib.util
import py_compile
from pathlib import Path

PATCH_MARKER = "# [COP-ARD PATCH: ETAD_BURST_SELECTION_V1]"

PATCHED_ETAD_MODULE = '''# SPDX-FileCopyrightText: Aresys S.r.l. <info@aresys.it>
# SPDX-License-Identifier: MIT
# [COP-ARD PATCH: ETAD_BURST_SELECTION_V1]

"""Loading of ETAD corrections with swath and TOPS burst-overlap selection."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Union

import numpy as np
import pandas as pd
from s1etad import ECorrectionType, Sentinel1Etad, Sentinel1EtadBurst
from scipy.interpolate import RegularGridInterpolator
from shapely.errors import ShapelyDeprecationWarning
from shapely.geometry import Point

# Suppress deprecation warning raised inside s1etad
warnings.filterwarnings("ignore", category=ShapelyDeprecationWarning)


def _burst_radar_coords(burst: Sentinel1EtadBurst, location: Point) -> tuple[float, float, float]:
    tau0, t0 = burst.geodetic_to_radar(location.y, location.x, location.z)
    tau0_val = float(np.asarray(tau0).ravel()[0])
    t0_val = float(np.asarray(t0).ravel()[0])
    azimuth_time, _ = burst.get_burst_grid()
    az_span = float(azimuth_time[-1] - azimuth_time[0])
    u_etad = (t0_val - float(azimuth_time[0])) / az_span if az_span > 0 else 0.5
    return tau0_val, t0_val, u_etad


def _extract_etad_correction(burst: Sentinel1EtadBurst, location: Point) -> tuple[float, float]:
    tau0_val, t0_val, _ = _burst_radar_coords(burst, location)
    correction = burst.get_correction(ECorrectionType.SUM, meter=True)
    rng_corrections = correction["x"]
    az_corrections = correction["y"]

    azimuth_time, range_time = burst.get_burst_grid()
    interpolator_rng = RegularGridInterpolator(
        points=(azimuth_time, range_time),
        values=rng_corrections,
        method="linear",
        bounds_error=False,
        fill_value=None,
    )
    interpolator_az = RegularGridInterpolator(
        points=(azimuth_time, range_time),
        values=az_corrections,
        method="linear",
        bounds_error=False,
        fill_value=None,
    )

    rng_val = float(np.asarray(interpolator_rng((t0_val, tau0_val))).ravel()[0])
    az_val = float(np.asarray(interpolator_az((t0_val, tau0_val))).ravel()[0])
    return rng_val, az_val


def _estimate_lines_per_burst(data_df: pd.DataFrame) -> dict[str, float]:
    lpb_by_swath: dict[str, float] = {}
    has_cols = {"swath", "burst", "azimuth_position", "peak_azimuth_from_burst_start"}.issubset(data_df.columns)
    if not has_cols:
        return lpb_by_swath

    for swath_val, grp in data_df.groupby("swath"):
        sub = grp.dropna(subset=["burst", "azimuth_position", "peak_azimuth_from_burst_start"])
        sub = sub[sub["burst"].astype(float) > 0]
        if not sub.empty:
            est = (
                sub["azimuth_position"].astype(float) - sub["peak_azimuth_from_burst_start"].astype(float)
            ) / sub["burst"].astype(float)
            med = float(np.median(est))
            if med > 100.0:
                lpb_by_swath[str(swath_val)] = med
    return lpb_by_swath


def _select_matching_burst(
    etad: Sentinel1Etad,
    candidates: pd.DataFrame,
    cr_point: Point,
    u_slc: float | None,
) -> Sentinel1EtadBurst:
    bursts = list(etad.iter_bursts(candidates))
    if len(bursts) == 1 or u_slc is None or np.isnan(u_slc):
        return bursts[0]

    best_burst = bursts[0]
    best_dist = float("inf")
    for candidate in bursts:
        _, _, u_etad = _burst_radar_coords(candidate, cr_point)
        dist = abs(u_etad - u_slc)
        if dist < best_dist:
            best_dist = dist
            best_burst = candidate
    return best_burst


def get_etad_corrections(
    etad_product_path: Union[str, Path],
    target_df: pd.DataFrame,
    data_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Retrieve ETAD range and azimuth ALE corrections [m] per (target_name, swath, burst)."""
    etad = Sentinel1Etad(etad_product_path)

    # Fallback when called without PTA data_df
    if data_df is None or not {"target_name", "swath", "burst"}.issubset(data_df.columns):
        corrections = []
        for _, row in target_df.iterrows():
            cr_point = Point(row["longitude_deg"], row["latitude_deg"], row["altitude_m"])
            cr_burst_location = etad.query_burst(geometry=cr_point)
            if cr_burst_location.empty:
                continue
            total_rng_correction, total_az_correction = _extract_etad_correction(
                burst=next(etad.iter_bursts(cr_burst_location)),
                location=cr_point,
            )
            corrections.append(
                {
                    "target_name": row["target_name"],
                    "etad_range_correction_[m]": total_rng_correction,
                    "etad_azimuth_correction_[m]": total_az_correction,
                }
            )
        return pd.DataFrame(corrections)

    target_coords: dict[str, Point] = {}
    for _, row in target_df.iterrows():
        key = str(row["target_name"]).strip()
        target_coords[key] = Point(float(row["longitude_deg"]), float(row["latitude_deg"]), float(row["altitude_m"]))

    lpb_by_swath = _estimate_lines_per_burst(data_df)
    has_peak_offset = "peak_azimuth_from_burst_start" in data_df.columns

    corrections = []
    for (target_name, swath, burst_idx), grp in data_df.groupby(["target_name", "swath", "burst"], dropna=False):
        cr_key = str(target_name).strip()
        cr_point = target_coords.get(cr_key)
        if cr_point is None:
            continue

        swath_clean = str(swath).strip().upper()
        candidates = etad.query_burst(geometry=cr_point, swath=swath_clean)
        if candidates.empty:
            candidates = etad.query_burst(geometry=cr_point)
        if candidates.empty:
            continue

        u_slc: float | None = None
        if has_peak_offset:
            offset_vals = pd.to_numeric(grp["peak_azimuth_from_burst_start"], errors="coerce").dropna()
            if not offset_vals.empty:
                lpb = lpb_by_swath.get(str(swath), 1500.0)
                u_slc = float(offset_vals.median()) / lpb

        matched_burst = _select_matching_burst(etad, candidates, cr_point, u_slc)
        total_rng_correction, total_az_correction = _extract_etad_correction(
            burst=matched_burst,
            location=cr_point,
        )

        corrections.append(
            {
                "target_name": target_name,
                "swath": swath,
                "burst": burst_idx,
                "etad_range_correction_[m]": total_rng_correction,
                "etad_azimuth_correction_[m]": total_az_correction,
            }
        )

    if not corrections:
        return pd.DataFrame(
            columns=[
                "target_name",
                "swath",
                "burst",
                "etad_range_correction_[m]",
                "etad_azimuth_correction_[m]",
            ]
        )

    return pd.DataFrame(corrections)
'''

OLD_PTA_ETAD_BLOCK = """        etad_corrections = get_etad_corrections(etad_product_path=config.etad_product_path, target_df=point_targets_df)
        data_df = data_df.merge(etad_corrections, on=["target_name"])"""

NEW_PTA_ETAD_BLOCK = """        # [COP-ARD PATCH: ETAD_BURST_SELECTION_V1]
        etad_corrections = get_etad_corrections(
            etad_product_path=config.etad_product_path,
            target_df=point_targets_df,
            data_df=data_df,
        )
        merge_keys = [c for c in ("target_name", "swath", "burst") if c in etad_corrections.columns and c in data_df.columns]
        data_df = data_df.merge(etad_corrections, on=merge_keys, how="left")"""

OLD_PTA_LOG_ANCHOR = """    # LOADING PRODUCT"""

NEW_PTA_LOG_ANCHOR = """    # [COP-ARD PATCH: ETAD_BURST_SELECTION_V1]
    log.info(
        "Active SCT corrections -> etad=%s, plate_tectonics=%s, solid_tides=%s, iono=%s, tropo=%s, sensor=%s",
        config.enable_etad_corrections,
        config.enable_plate_tectonics_correction,
        config.enable_solid_tides_correction,
        config.enable_ionospheric_correction,
        config.enable_tropospheric_correction,
        config.enable_sensor_specific_processing_corrections,
    )

    # LOADING PRODUCT"""


def find_sct_root() -> Path:
    spec = importlib.util.find_spec("sct")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("Package 'sct' is not installed in this Python environment.")
    return Path(list(spec.submodule_search_locations)[0])


def patch_etad_module(etad_file: Path, force: bool, verify_only: bool) -> None:
    current = etad_file.read_text(encoding="utf-8")
    if PATCH_MARKER in current and not force:
        print(f"[OK] Already patched: {etad_file}")
        return
    if verify_only:
        raise SystemExit(f"[MISSING PATCH] {etad_file}")

    etad_file.write_text(PATCHED_ETAD_MODULE, encoding="utf-8")
    py_compile.compile(str(etad_file), doraise=True)
    print(f"[PATCHED] {etad_file}")


def patch_pta_module(pta_file: Path, verify_only: bool) -> None:
    content = pta_file.read_text(encoding="utf-8")
    already_merged = "data_df=data_df," in content and PATCH_MARKER in content
    already_logged = "Active SCT corrections ->" in content

    if already_merged and already_logged:
        print(f"[OK] Already patched: {pta_file}")
        return
    if verify_only:
        raise SystemExit(f"[MISSING PATCH] {pta_file}")

    if not already_merged:
        if OLD_PTA_ETAD_BLOCK not in content:
            raise RuntimeError(
                f"Expected ETAD merge block not found in {pta_file}. Refusing to patch an unrecognized SCT version."
            )
        content = content.replace(OLD_PTA_ETAD_BLOCK, NEW_PTA_ETAD_BLOCK, 1)

    if not already_logged:
        if OLD_PTA_LOG_ANCHOR not in content:
            raise RuntimeError(f"Expected anchor '{OLD_PTA_LOG_ANCHOR}' not found in {pta_file}.")
        content = content.replace(OLD_PTA_LOG_ANCHOR, NEW_PTA_LOG_ANCHOR, 1)

    pta_file.write_text(content, encoding="utf-8")
    py_compile.compile(str(pta_file), doraise=True)
    print(f"[PATCHED] {pta_file}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch Aresys SCT ETAD burst lookup in the current venv.")
    parser.add_argument("--force", action="store_true", help="Re-write patched etad_corrections_main.py even if already patched.")
    parser.add_argument("--verify-only", action="store_true", help="Check whether the patch is applied without modifying files.")
    args = parser.parse_args()

    sct_root = find_sct_root()
    etad_file = sct_root / "core" / "etad_corrections_main.py"
    pta_file = sct_root / "analyses" / "point_target_analysis.py"

    if not etad_file.is_file() or not pta_file.is_file():
        raise FileNotFoundError(f"Expected legacy SCT files not found under {sct_root}")

    patch_etad_module(etad_file, force=args.force, verify_only=args.verify_only)
    patch_pta_module(pta_file, verify_only=args.verify_only)
    print("[OK] SCT ETAD burst-selection patch verified.")


if __name__ == "__main__":
    main()
