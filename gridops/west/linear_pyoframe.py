"""Pyoframe-based LP backend for the U.S. Western Interconnection economic dispatch model.

This module implements the exact mathematical formulation of
:mod:`gridops.west.linear` using `Pyoframe <https://pyoframe.com/>`_ (Polars
DataFrame algebra backed by `PyOptInterface <https://metab0t.github.io/PyOptInterface/>`_).

Key design choices:

* **Exact mathematical parity:** Includes all generator fuel types, thermal
  ramping with ``OutageAllowance``, outage-group capacity losses, nuclear
  must-run injections (and ``<bus>_NUCLEAR`` rows in ``mwh_file``), DC power
  flow with ``LineToBusMap`` (``+1`` at *from*, ``-1`` at *to*),
  ``DummyFlow`` absolute-flow penalty, hydro min/max/total limits, renewable
  curtailment, and storage dynamics.
* **Column bounds instead of redundant bound rows:** Generator capacity caps,
  hydro min/max bounds, variable renewable availability, hour-1 thermal ramp
  limits, and hour-1 storage headroom/energy bounds are enforced directly as
  LP variable bounds via PyOptInterface. This cuts LP row count roughly in
  half relative to row-based bound constraints while remaining mathematically
  identical.
* **Consistent LMP dual sign:** All decision variables in the bus power
  balance are placed on the left-hand side with net demand
  ``HorizonDemand - HorizonMustrunLimit`` on the right-hand side, ensuring
  the dual variable equals ``+LMP`` (``$/MWh``) consistently across all buses.
* **Cold-start rebuild vs. warm-start persistent reuse:** When
  ``warmstart=False`` (default), a fresh lightweight Pyoframe model is built
  for each horizon, guaranteeing a clean solver state with no stale basis.
  When ``warmstart=True``, a single persistent Pyoframe model is built once
  and updated in place via PyOptInterface across horizons so the underlying
  solver (e.g., HiGHS simplex or Gurobi) reuses its previous basis.
* **Serializable restart files:** Because live PyOptInterface C++ solver
  instances cannot be pickled, restart files store the serializable simulation
  state (``initial_gen``, ``initial_soc``, ``sim_data``, accumulated output
  lists, and ``solver_parameters``) and reconstruct the Pyoframe model on
  resume.
"""

from __future__ import annotations

import contextlib
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

import cloudpickle
import numpy as np
import pandas as pd

from gridops import configuration
from gridops.solvers import PYOFRAME_SUPPORTED_SOLVERS
from gridops.utilities import (
    clear_restart_files,
    get_restart_file,
    write_restart_file,
    write_solver_parameters,
)
from gridops.west.launch import (
    MUST_RUN_NAME_SUFFIX,
    MUST_RUN_TYPE,
    SNAP_TOL,
    _snap,
    load_simulation_data,
)
from gridops.west.linear import (
    DUMMY_FLOW_PENALTY,
    PU_BASE_MVA,
    REFERENCE_BUS,
    RENEWABLE_GEN_COST,
    SLACK_PENALTY,
    STORAGE_COST,
)

logger = logging.getLogger(__name__)

# Voltage angle bound (radians), matching gridops.west.linear.
THETA_BOUND: float = 3.1415

# Canonical generator fuel-type ordering matching Pyomo's
# Generators = Thermal | Hydro | Solar | Wind | OffshoreWind.
_THERMAL_TYPES: Tuple[str, ...] = ("Coal", "Oil", "Gas", "Biomass", "Geothermal")
_OUTAGE_TYPES: Tuple[str, ...] = ("Coal", "Gas")
_VRE_TYPES: Tuple[str, ...] = ("Solar", "Wind", "OffshoreWind")


def _import_pyoframe():
    """Lazily import ``polars``, ``pyoframe``, and ``pyoptinterface``."""
    try:
        import polars as pl
        import pyoframe as pf
        import pyoptinterface as poi
    except ImportError as exc:
        raise ImportError(
            "The 'pyoframe' backend requires optional dependencies. "
            "Install them with: pip install \"gridops[pyoframe]\""
        ) from exc
    return pl, pf, poi


@contextlib.contextmanager
def _pyoframe_silent_context(silent: bool):
    """Temporarily silence Pyoframe solver-initialization banner when requested."""
    _, pf, _ = _import_pyoframe()
    prev_silent = pf.Config._initialize_silent
    try:
        if silent:
            pf.Config._initialize_silent = True
        yield pf
    finally:
        pf.Config._initialize_silent = prev_silent


def _should_silence_solver(solver_params: Optional[Dict[str, Any]]) -> bool:
    """Return True if *solver_params* disables solver console output."""
    if not solver_params:
        return False
    if solver_params.get("output_flag") is False:
        return True
    if solver_params.get("log_to_console") is False:
        return True
    if solver_params.get("OutputFlag") == 0:
        return True
    if solver_params.get("LogToConsole") == 0:
        return True
    return False


def _snap_array(arr: np.ndarray, tol: float = SNAP_TOL) -> np.ndarray:
    """Vectorized equivalent of :func:`gridops.west.launch._snap`."""
    arr = np.asarray(arr, dtype=np.float64)
    return np.where(np.abs(arr) < tol, 0.0, arr)


# ===========================================================================
# Static topology / index cache and horizon-data container
# ===========================================================================

@dataclass
class _WestStaticIndex:
    """Ordered entity lists, static parameter arrays, and Polars topology maps."""

    buses: List[str]
    lines: List[str]
    storage_units: List[str]
    thermal_gens: List[str]
    thermal_types: List[str]
    outage_mask: np.ndarray            # bool[G_th]
    hydro_gens: List[str]
    vre_gens: List[str]
    vre_types: List[str]

    bus_to_idx: Dict[str, int]
    line_to_idx: Dict[str, int]
    st_to_idx: Dict[str, int]
    th_to_idx: Dict[str, int]
    hy_to_idx: Dict[str, int]
    vre_to_idx: Dict[str, int]

    ref_bus_idx: Optional[int]

    # Static generator arrays
    th_maxcap: np.ndarray              # float64[G_th]
    th_heat_rate: np.ndarray           # float64[G_th]
    th_var_om: np.ndarray              # float64[G_th]
    th_ramp: np.ndarray                # float64[G_th]
    hy_maxcap: np.ndarray              # float64[G_hy]

    # Static line arrays
    line_reactance: np.ndarray         # float64[L]
    line_flow_lim: np.ndarray          # float64[L]

    # Static storage arrays
    st_charge_rate: np.ndarray         # float64[S]
    st_discharge_rate: np.ndarray      # float64[S]
    st_min_soc: np.ndarray             # float64[S]
    st_max_soc: np.ndarray             # float64[S]
    st_charge_eff: np.ndarray          # float64[S]
    st_discharge_eff: np.ndarray       # float64[S]

    # Static Polars DataFrames (shared across horizons)
    buses_df: Any
    lines_df: Any
    line_bus_coeff_df: Any
    line_react_df: Any
    th_df: Any
    th_bus_map: Any
    th_ramp_df: Any
    hy_df: Any
    hy_bus_map: Any
    vre_df: Any
    vre_bus_map: Any
    st_df: Any
    st_bus_map: Any
    st_effc_df: Any
    st_inv_effc_df: Any
    st_effd_df: Any
    st_inv_effd_df: Any
    st_max_soc_over_effc_df: Any
    st_neg_min_soc_times_effd_df: Any
    st_ratio_df: Any
    st_dr_df: Any

    # Must-run base capacity per bus and buses with positive must-run
    base_must_run: np.ndarray          # float64[B]
    must_run_bus_indices: List[int]

    # Optional pre-extracted time-series matrices (populated when DataFrames exist)
    demand_mat: Optional[np.ndarray] = None       # float64[T, B]
    vre_mat: Optional[np.ndarray] = None          # float64[T, G_vre]
    fuel_price_mat: Optional[np.ndarray] = None   # float64[D, G_th]
    hydro_max_mat: Optional[np.ndarray] = None    # float64[D, G_hy]
    hydro_min_mat: Optional[np.ndarray] = None    # float64[D, G_hy]
    hydro_total_mat: Optional[np.ndarray] = None  # float64[D, G_hy]
    outage_groups: List[Tuple[str, np.ndarray, int]] = field(default_factory=list)
    n_nucs: int = 0
    df_losses: Any = None


@dataclass
class _HorizonArrays:
    """Numeric arrays defining one optimization horizon."""

    horizon_hours: int
    demand: np.ndarray                      # float64[H, B]
    must_run: np.ndarray                    # float64[H, B]
    net_demand: np.ndarray                  # float64[H, B]
    th_cost: np.ndarray                     # float64[G_th]
    th_lb: np.ndarray                       # float64[H, G_th]
    th_ub: np.ndarray                       # float64[H, G_th]
    th_ramp_dn_rhs_t_gt_0: np.ndarray       # float64[H-1, G_th]
    hy_lb: np.ndarray                       # float64[H, G_hy]
    hy_ub: np.ndarray                       # float64[H, G_hy]
    hy_total: np.ndarray                    # float64[G_hy]
    vre_ub: np.ndarray                      # float64[H, G_vre]
    initial_soc: np.ndarray                 # float64[S]
    st_ch_ub_t0: np.ndarray                 # float64[S]
    st_dis_ub_t0: np.ndarray                # float64[S]


def _build_static_index(data: Dict[str, Any]) -> _WestStaticIndex:
    """Build ordered entity indices, NumPy static arrays, and Polars topology maps."""
    pl, _, _ = _import_pyoframe()

    buses: List[str] = list(data["buses"])
    lines: List[str] = list(data["lines"])
    storage_units: List[str] = list(data["storage_units"])
    gen_sets: Dict[str, List[str]] = data["gen_sets"]
    gp: Dict[str, Dict[str, Any]] = data["gen_params"]
    lp: Dict[str, Dict[str, Any]] = data.get("line_params", {})
    sp: Dict[str, Dict[str, Any]] = data.get("storage_params", {})

    thermal_gens: List[str] = []
    thermal_types: List[str] = []
    outage_flags: List[bool] = []
    for ftype in _THERMAL_TYPES:
        for g in gen_sets.get(ftype, []):
            thermal_gens.append(g)
            thermal_types.append(ftype)
            outage_flags.append(ftype in _OUTAGE_TYPES)

    hydro_gens: List[str] = list(gen_sets.get("Hydro", []))

    vre_gens: List[str] = []
    vre_types: List[str] = []
    for ftype in _VRE_TYPES:
        for g in gen_sets.get(ftype, []):
            vre_gens.append(g)
            vre_types.append(ftype)

    bus_to_idx = {b: i for i, b in enumerate(buses)}
    line_to_idx = {l: i for i, l in enumerate(lines)}
    st_to_idx = {s: i for i, s in enumerate(storage_units)}
    th_to_idx = {g: i for i, g in enumerate(thermal_gens)}
    hy_to_idx = {g: i for i, g in enumerate(hydro_gens)}
    vre_to_idx = {g: i for i, g in enumerate(vre_gens)}

    ref_bus_idx = bus_to_idx.get(REFERENCE_BUS)

    # Static generator arrays
    n_th = len(thermal_gens)
    th_maxcap = np.array([_snap(float(gp[g]["maxcap"])) for g in thermal_gens], dtype=np.float64)
    th_heat_rate = np.array([float(gp[g]["heat_rate"]) for g in thermal_gens], dtype=np.float64)
    th_var_om = np.array([float(gp[g]["var_om"]) for g in thermal_gens], dtype=np.float64)
    th_ramp = np.array([float(gp[g]["ramp"]) for g in thermal_gens], dtype=np.float64)
    outage_mask = np.array(outage_flags, dtype=bool)

    n_hy = len(hydro_gens)
    hy_maxcap = np.array([_snap(float(gp[g]["maxcap"])) for g in hydro_gens], dtype=np.float64)

    n_vre = len(vre_gens)

    # Static line arrays
    n_lines = len(lines)
    line_reactance = np.array([float(lp[l]["reactance"]) for l in lines], dtype=np.float64)
    line_flow_lim = np.array([float(lp[l]["flow_lim"]) for l in lines], dtype=np.float64)

    # Static storage arrays
    n_st = len(storage_units)
    st_charge_rate = np.array([float(sp[s]["charge_rate"]) for s in storage_units], dtype=np.float64)
    st_discharge_rate = np.array([float(sp[s]["discharge_rate"]) for s in storage_units], dtype=np.float64)
    st_min_soc = np.array([float(sp[s]["min_SoC"]) for s in storage_units], dtype=np.float64)
    st_max_soc = np.array([float(sp[s]["max_SoC"]) for s in storage_units], dtype=np.float64)
    st_charge_eff = np.array([float(sp[s]["charge_eff"]) for s in storage_units], dtype=np.float64)
    st_discharge_eff = np.array([float(sp[s]["discharge_eff"]) for s in storage_units], dtype=np.float64)

    # Static Polars DataFrames
    buses_df = pl.DataFrame({"b": np.arange(len(buses), dtype=np.int32)})
    lines_df = pl.DataFrame({"l": np.arange(n_lines, dtype=np.int32)}) if n_lines else None
    th_df = pl.DataFrame({"g": np.arange(n_th, dtype=np.int32)}) if n_th else None
    hy_df = pl.DataFrame({"h": np.arange(n_hy, dtype=np.int32)}) if n_hy else None
    vre_df = pl.DataFrame({"v": np.arange(n_vre, dtype=np.int32)}) if n_vre else None
    st_df = pl.DataFrame({"s": np.arange(n_st, dtype=np.int32)}) if n_st else None

    # Sparse incidence maps
    bus_to_unit_map = data.get("bus_to_unit_map", {})
    th_g_ids: List[int] = []
    th_b_ids: List[int] = []
    hy_h_ids: List[int] = []
    hy_b_ids: List[int] = []
    vre_v_ids: List[int] = []
    vre_b_ids: List[int] = []
    for (g, b), val in bus_to_unit_map.items():
        if val == 0 or b not in bus_to_idx:
            continue
        bi = bus_to_idx[b]
        if g in th_to_idx:
            th_g_ids.append(th_to_idx[g])
            th_b_ids.append(bi)
        elif g in hy_to_idx:
            hy_h_ids.append(hy_to_idx[g])
            hy_b_ids.append(bi)
        elif g in vre_to_idx:
            vre_v_ids.append(vre_to_idx[g])
            vre_b_ids.append(bi)

    th_bus_map = (
        pl.DataFrame({"g": np.array(th_g_ids, dtype=np.int32), "b": np.array(th_b_ids, dtype=np.int32)})
        if th_g_ids else None
    )
    hy_bus_map = (
        pl.DataFrame({"h": np.array(hy_h_ids, dtype=np.int32), "b": np.array(hy_b_ids, dtype=np.int32)})
        if hy_h_ids else None
    )
    vre_bus_map = (
        pl.DataFrame({"v": np.array(vre_v_ids, dtype=np.int32), "b": np.array(vre_b_ids, dtype=np.int32)})
        if vre_v_ids else None
    )

    th_ramp_df = (
        pl.DataFrame({"g": np.arange(n_th, dtype=np.int32), "ramp": th_ramp})
        if n_th else None
    )

    line_l_ids: List[int] = []
    line_b_ids: List[int] = []
    line_coeffs: List[float] = []
    for (l, b), coeff in data.get("line_to_bus_map", {}).items():
        if coeff == 0 or l not in line_to_idx or b not in bus_to_idx:
            continue
        line_l_ids.append(line_to_idx[l])
        line_b_ids.append(bus_to_idx[b])
        line_coeffs.append(float(coeff))

    line_bus_coeff_df = (
        pl.DataFrame({
            "l": np.array(line_l_ids, dtype=np.int32),
            "b": np.array(line_b_ids, dtype=np.int32),
            "coeff": np.array(line_coeffs, dtype=np.float64),
        })
        if line_l_ids else None
    )
    line_react_df = (
        pl.DataFrame({"l": np.arange(n_lines, dtype=np.int32), "x": line_reactance})
        if n_lines else None
    )

    st_s_ids: List[int] = []
    st_b_ids: List[int] = []
    for (s, b), val in data.get("bus_to_storage_map", {}).items():
        if val == 0 or s not in st_to_idx or b not in bus_to_idx:
            continue
        st_s_ids.append(st_to_idx[s])
        st_b_ids.append(bus_to_idx[b])
    st_bus_map = (
        pl.DataFrame({"s": np.array(st_s_ids, dtype=np.int32), "b": np.array(st_b_ids, dtype=np.int32)})
        if st_s_ids else None
    )

    if n_st:
        st_idx_arr = np.arange(n_st, dtype=np.int32)
        st_effc_df = pl.DataFrame({"s": st_idx_arr, "effc": st_charge_eff})
        st_inv_effc_df = pl.DataFrame({"s": st_idx_arr, "inv_effc": 1.0 / st_charge_eff})
        st_effd_df = pl.DataFrame({"s": st_idx_arr, "effd": st_discharge_eff})
        st_inv_effd_df = pl.DataFrame({"s": st_idx_arr, "inv_effd": 1.0 / st_discharge_eff})
        st_max_soc_over_effc_df = pl.DataFrame({"s": st_idx_arr, "rhs": st_max_soc / st_charge_eff})
        st_neg_min_soc_times_effd_df = pl.DataFrame({"s": st_idx_arr, "rhs": -st_min_soc * st_discharge_eff})
        st_ratio_df = pl.DataFrame({"s": st_idx_arr, "ratio": st_discharge_rate / st_charge_rate})
        st_dr_df = pl.DataFrame({"s": st_idx_arr, "dr": st_discharge_rate})
    else:
        st_effc_df = st_inv_effc_df = st_effd_df = st_inv_effd_df = None
        st_max_soc_over_effc_df = st_neg_min_soc_times_effd_df = None
        st_ratio_df = st_dr_df = None

    # Base must-run capacity per bus
    sim_must_run: Dict[str, float] = data.get("sim_must_run", {})
    base_must_run = np.array([_snap(float(sim_must_run.get(b, 0.0))) for b in buses], dtype=np.float64)
    # Match launch.py ordering: iterate sim_must_run items where cap > 0 and bus is in model.buses
    must_run_bus_indices = [
        bus_to_idx[b]
        for b, cap in sim_must_run.items()
        if cap > 0.0 and b in bus_to_idx
    ]

    idx = _WestStaticIndex(
        buses=buses,
        lines=lines,
        storage_units=storage_units,
        thermal_gens=thermal_gens,
        thermal_types=thermal_types,
        outage_mask=outage_mask,
        hydro_gens=hydro_gens,
        vre_gens=vre_gens,
        vre_types=vre_types,
        bus_to_idx=bus_to_idx,
        line_to_idx=line_to_idx,
        st_to_idx=st_to_idx,
        th_to_idx=th_to_idx,
        hy_to_idx=hy_to_idx,
        vre_to_idx=vre_to_idx,
        ref_bus_idx=ref_bus_idx,
        th_maxcap=th_maxcap,
        th_heat_rate=th_heat_rate,
        th_var_om=th_var_om,
        th_ramp=th_ramp,
        hy_maxcap=hy_maxcap,
        line_reactance=line_reactance,
        line_flow_lim=line_flow_lim,
        st_charge_rate=st_charge_rate,
        st_discharge_rate=st_discharge_rate,
        st_min_soc=st_min_soc,
        st_max_soc=st_max_soc,
        st_charge_eff=st_charge_eff,
        st_discharge_eff=st_discharge_eff,
        buses_df=buses_df,
        lines_df=lines_df,
        line_bus_coeff_df=line_bus_coeff_df,
        line_react_df=line_react_df,
        th_df=th_df,
        th_bus_map=th_bus_map,
        th_ramp_df=th_ramp_df,
        hy_df=hy_df,
        hy_bus_map=hy_bus_map,
        vre_df=vre_df,
        vre_bus_map=vre_bus_map,
        st_df=st_df,
        st_bus_map=st_bus_map,
        st_effc_df=st_effc_df,
        st_inv_effc_df=st_inv_effc_df,
        st_effd_df=st_effd_df,
        st_inv_effd_df=st_inv_effd_df,
        st_max_soc_over_effc_df=st_max_soc_over_effc_df,
        st_neg_min_soc_times_effd_df=st_neg_min_soc_times_effd_df,
        st_ratio_df=st_ratio_df,
        st_dr_df=st_dr_df,
        base_must_run=base_must_run,
        must_run_bus_indices=must_run_bus_indices,
    )

    # Pre-extract time-series matrices if full simulation DataFrames are present
    if "df_demand" in data:
        _attach_timeseries_matrices(idx, data)

    return idx


def _attach_timeseries_matrices(idx: _WestStaticIndex, data: Dict[str, Any]) -> None:
    """Pre-align time-series DataFrames to ordered entity arrays for fast horizon slicing."""
    df_demand: pd.DataFrame = data["df_demand"]
    n_hours = len(df_demand)
    demand_mat = np.zeros((n_hours, len(idx.buses)), dtype=np.float64)
    for bi, b in enumerate(idx.buses):
        if b in df_demand.columns:
            demand_mat[:, bi] = df_demand[b].to_numpy(dtype=np.float64)
    idx.demand_mat = _snap_array(demand_mat)

    # VRE profiles (Solar, Wind, OffshoreWind)
    if idx.vre_gens:
        vre_mat = np.zeros((n_hours, len(idx.vre_gens)), dtype=np.float64)
        source_map = {
            "Solar": (data["df_solar"], data["solar_bus_map"]),
            "Wind": (data["df_wind"], data["wind_bus_map"]),
            "OffshoreWind": (data["df_offshorewind"], data["offshorewind_bus_map"]),
        }
        for vi, (g, ftype) in enumerate(zip(idx.vre_gens, idx.vre_types)):
            df_src, bmap = source_map[ftype]
            bus = bmap.get(g)
            if bus and bus in df_src.columns:
                vre_mat[:, vi] = df_src[bus].to_numpy(dtype=np.float64)[:n_hours]
        idx.vre_mat = _snap_array(vre_mat)
    else:
        idx.vre_mat = np.empty((n_hours, 0), dtype=np.float64)

    # Daily fuel prices
    if idx.thermal_gens:
        df_fp: pd.DataFrame = data["df_fuel_prices"]
        missing = [g for g in idx.thermal_gens if g not in df_fp.columns]
        if missing:
            raise ValueError(
                f"Fuel price for generator {missing[0]} not found in fuel_prices_file."
            )
        idx.fuel_price_mat = _snap_array(df_fp[idx.thermal_gens].to_numpy(dtype=np.float64))
    else:
        idx.fuel_price_mat = np.empty((len(data["df_fuel_prices"]), 0), dtype=np.float64)

    # Daily hydro limits
    if idx.hydro_gens:
        hbmap = data["hydro_bus_map"]
        hydro_buses = [hbmap[g] for g in idx.hydro_gens]
        idx.hydro_max_mat = _snap_array(data["df_hydro_max"][hydro_buses].to_numpy(dtype=np.float64))
        idx.hydro_min_mat = _snap_array(data["df_hydro_min"][hydro_buses].to_numpy(dtype=np.float64))
        idx.hydro_total_mat = data["df_hydro_total"][hydro_buses].to_numpy(dtype=np.float64)
    else:
        n_d = len(data["df_hydro_max"])
        idx.hydro_max_mat = np.empty((n_d, 0), dtype=np.float64)
        idx.hydro_min_mat = np.empty((n_d, 0), dtype=np.float64)
        idx.hydro_total_mat = np.empty((n_d, 0), dtype=np.float64)

    # Outage groups (preserving dict order for exact sequential loss subtraction)
    loss_dict: Dict[str, List[str]] = data.get("loss_dict", {})
    groups: List[Tuple[str, np.ndarray, int]] = []
    for group_name, gen_list in loss_dict.items():
        n_in_group = len(gen_list)
        if n_in_group == 0:
            continue
        # Only outage-eligible generators (Coal/Gas) have HorizonGenLimit
        g_indices = np.array(
            [idx.th_to_idx[g] for g in gen_list if g in idx.th_to_idx and idx.outage_mask[idx.th_to_idx[g]]],
            dtype=np.int32,
        )
        if len(g_indices) > 0:
            groups.append((group_name, g_indices, n_in_group))
    idx.outage_groups = groups
    idx.n_nucs = len(data.get("nucs", []))
    idx.df_losses = data.get("df_losses")


def _slice_horizon_arrays(
    idx: _WestStaticIndex,
    horizon_idx: int,
    horizon_hours: int,
    initial_gen: np.ndarray,
    initial_soc: np.ndarray,
    enforce_t1_ramp: bool,
) -> _HorizonArrays:
    """Compute all time-varying arrays for one horizon, matching ``launch._update_horizon_params``."""
    h_start_0idx = horizon_idx * horizon_hours
    h_start_1idx = h_start_0idx + 1
    day_0idx = h_start_0idx // 24
    n_horizon_days = max(1, horizon_hours // 24)

    h_slice = slice(h_start_0idx, h_start_0idx + horizon_hours)
    abs_hours = np.arange(h_start_1idx, h_start_1idx + horizon_hours, dtype=np.int64)

    # Demand [H, B]
    demand = np.ascontiguousarray(idx.demand_mat[h_slice], dtype=np.float64)

    # Must-run limit [H, B] with nuclear outage loss adjustment
    must_run = np.broadcast_to(idx.base_must_run[None, :], (horizon_hours, len(idx.buses))).copy()
    if idx.n_nucs > 0 and idx.df_losses is not None:
        nuc_loss = idx.df_losses.loc[abs_hours, "Nuclear_ovr_1000"].to_numpy(dtype=np.float64) / idx.n_nucs
        must_run = _snap_array(np.maximum(0.0, must_run - nuc_loss[:, None]))

    net_demand = np.ascontiguousarray(demand - must_run, dtype=np.float64)

    # Thermal fuel prices -> marginal cost [G_th]
    n_th = len(idx.thermal_gens)
    if n_th:
        fp = idx.fuel_price_mat[day_0idx]
        th_cost = np.ascontiguousarray(idx.th_heat_rate * fp + idx.th_var_om, dtype=np.float64)

        # Thermal capacity upper bounds [H, G_th]
        gen_cap = np.broadcast_to(idx.th_maxcap[None, :], (horizon_hours, n_th)).copy()
        if idx.df_losses is not None and idx.outage_groups:
            for group_name, g_indices, n_in_group in idx.outage_groups:
                loss_h = idx.df_losses.loc[abs_hours, group_name].to_numpy(dtype=np.float64) / n_in_group
                gen_cap[:, g_indices] = _snap_array(
                    np.maximum(0.0, gen_cap[:, g_indices] - loss_h[:, None])
                )

        # OutageAllowance [H, G_th] (only nonzero for Outage generators)
        outage_allow = np.zeros((horizon_hours, n_th), dtype=np.float64)
        out_cols = np.flatnonzero(idx.outage_mask)
        if len(out_cols) > 0:
            # t = 0: prev_cap = InitialMwh[g]
            outage_allow[0, out_cols] = _snap_array(
                np.maximum(0.0, initial_gen[out_cols] - gen_cap[0, out_cols])
            )
            if horizon_hours > 1:
                outage_allow[1:, out_cols] = _snap_array(
                    np.maximum(0.0, gen_cap[:-1, out_cols] - gen_cap[1:, out_cols])
                )

        th_lb = np.zeros((horizon_hours, n_th), dtype=np.float64)
        th_ub = gen_cap.copy()
        if enforce_t1_ramp:
            # Hour-1 ramp constraints depend only on constant InitialMwh[g]:
            #   mwh[g, 0] <= InitialMwh[g] + ramp[g]
            #   mwh[g, 0] >= InitialMwh[g] - ramp[g] - OutageAllowance[g, 0]
            th_ub[0, :] = np.minimum(th_ub[0, :], initial_gen + idx.th_ramp)
            th_lb[0, :] = np.maximum(0.0, initial_gen - idx.th_ramp - outage_allow[0, :])
            # Guard against tiny floating-point/snap inversions (lb > ub by <= SNAP_TOL)
            tiny_inv = (th_lb[0, :] > th_ub[0, :]) & ((th_lb[0, :] - th_ub[0, :]) <= SNAP_TOL)
            th_lb[0, tiny_inv] = th_ub[0, tiny_inv]

        if horizon_hours > 1:
            th_ramp_dn_rhs_t_gt_0 = np.ascontiguousarray(
                idx.th_ramp[None, :] + outage_allow[1:, :], dtype=np.float64
            )
        else:
            th_ramp_dn_rhs_t_gt_0 = np.empty((0, n_th), dtype=np.float64)
    else:
        th_cost = np.empty(0, dtype=np.float64)
        th_lb = np.empty((horizon_hours, 0), dtype=np.float64)
        th_ub = np.empty((horizon_hours, 0), dtype=np.float64)
        th_ramp_dn_rhs_t_gt_0 = np.empty((max(0, horizon_hours - 1), 0), dtype=np.float64)

    # Hydro limits [H, G_hy] and budget [G_hy]
    n_hy = len(idx.hydro_gens)
    if n_hy:
        hmax = np.minimum(idx.hy_maxcap, idx.hydro_max_mat[day_0idx])
        hmin = idx.hydro_min_mat[day_0idx]
        htotal = _snap_array(
            np.sum(idx.hydro_total_mat[day_0idx : day_0idx + n_horizon_days], axis=0)
        )
        hy_lb = np.broadcast_to(hmin[None, :], (horizon_hours, n_hy)).copy()
        hy_ub = np.broadcast_to(hmax[None, :], (horizon_hours, n_hy)).copy()
    else:
        hy_lb = np.empty((horizon_hours, 0), dtype=np.float64)
        hy_ub = np.empty((horizon_hours, 0), dtype=np.float64)
        htotal = np.empty(0, dtype=np.float64)

    # VRE availability [H, G_vre]
    if idx.vre_gens:
        vre_ub = np.ascontiguousarray(idx.vre_mat[h_slice], dtype=np.float64)
    else:
        vre_ub = np.empty((horizon_hours, 0), dtype=np.float64)

    # Storage hour-1 charge/discharge bounds from InitialSoC
    n_st = len(idx.storage_units)
    if n_st:
        st_ch_ub_t0 = np.maximum(
            0.0,
            np.minimum(
                idx.st_charge_rate,
                (idx.st_max_soc - initial_soc) / idx.st_charge_eff,
            ),
        )
        st_dis_ub_t0 = np.maximum(
            0.0,
            np.minimum(
                idx.st_discharge_rate,
                (initial_soc - idx.st_min_soc) * idx.st_discharge_eff,
            ),
        )
    else:
        st_ch_ub_t0 = np.empty(0, dtype=np.float64)
        st_dis_ub_t0 = np.empty(0, dtype=np.float64)

    return _HorizonArrays(
        horizon_hours=horizon_hours,
        demand=demand,
        must_run=must_run,
        net_demand=net_demand,
        th_cost=th_cost,
        th_lb=th_lb,
        th_ub=th_ub,
        th_ramp_dn_rhs_t_gt_0=th_ramp_dn_rhs_t_gt_0,
        hy_lb=hy_lb,
        hy_ub=hy_ub,
        hy_total=htotal,
        vre_ub=vre_ub,
        initial_soc=initial_soc.copy(),
        st_ch_ub_t0=st_ch_ub_t0,
        st_dis_ub_t0=st_dis_ub_t0,
    )


# ===========================================================================
# PyOptInterface fast low-level helpers
# ===========================================================================

def _grid_df(pl, t_len: int, i_len: int, i_name: str, val_name: str, values_2d: np.ndarray, t_start: int = 0):
    """Build a 2-D Polars DataFrame ``(t, i_name, val_name)`` from a ``[t_len, i_len]`` array."""
    t_col = np.repeat(np.arange(t_start, t_start + t_len, dtype=np.int32), i_len)
    i_col = np.tile(np.arange(i_len, dtype=np.int32), t_len)
    return pl.DataFrame({
        "t": t_col,
        i_name: i_col,
        val_name: np.asarray(values_2d, dtype=np.float64).reshape(-1),
    })


def _ordered_var_indices(var, dims: List[str], poi) -> List[Any]:
    ids = var.data.sort(dims)["__variable_id"].to_list()
    return [poi.VariableIndex(i) for i in ids]


def _ordered_con_indices(con, dims: List[str], poi) -> List[Any]:
    ids = con.data.sort(dims)["__constraint_id"].to_list()
    ctype = poi.ConstraintType.Linear
    return [poi.ConstraintIndex(ctype, i) for i in ids]


def _set_var_bounds_1d(
    poi_model,
    vids: List[Any],
    lb: Optional[np.ndarray],
    ub: Optional[np.ndarray],
    *,
    lb_scalar: Optional[float] = None,
) -> None:
    """Set variable column bounds via two-sided ``set_variable_bounds``.

    Always prefers ``set_variable_bounds(v, lo, hi)`` over single-sided
    ``set_variable_upper_bound``: in PyOptInterface's HiGHS binding,
    single-sided updates query the existing column first (O(col_nnz) after
    constraints exist), whereas two-sided updates are O(1).
    """
    set_b = poi_model.set_variable_bounds
    if lb is not None and ub is not None:
        for v, lo, hi in zip(vids, lb.tolist(), ub.tolist()):
            set_b(v, lo, hi)
    elif lb_scalar is not None and ub is not None:
        lo = float(lb_scalar)
        for v, hi in zip(vids, ub.tolist()):
            set_b(v, lo, hi)


def _set_eq_con_rhs(poi_model, cids: List[Any], rhs: np.ndarray) -> None:
    """Update RHS of ``==`` constraints built without ``CONST_TERM``."""
    set_r = poi_model.set_normalized_rhs
    for c, val in zip(cids, rhs.tolist()):
        set_r(c, val)


def _set_le_con_rhs_via_const(poi_model, cids: List[Any], rhs: np.ndarray, const_var: Any) -> None:
    """Update RHS of ``<=`` constraints via Pyoframe's ``CONST_TERM`` (variable 0).

    In Pyoframe, every inequality ``lhs <= rhs`` with nonzero ``rhs`` is stored
    as ``lhs - rhs * ONE <= 0`` (where ``ONE`` is variable 0 fixed to 1).
    Updating the coefficient on ``ONE`` preserves the ``<=`` sense in
    PyOptInterface's HiGHS wrapper (whereas ``set_normalized_rhs`` resets both
    row bounds to the same value, converting ``<=`` to ``==``).
    """
    set_c = poi_model.set_normalized_coefficient
    for c, val in zip(cids, rhs.tolist()):
        set_c(c, const_var, -val)


def _set_obj_coeffs(poi_model, vids: List[Any], coeffs: np.ndarray) -> None:
    set_c = poi_model.set_objective_coefficient
    for v, val in zip(vids, coeffs.tolist()):
        set_c(v, val)


def _get_var_values(poi_model, vids: List[Any], shape: Tuple[int, ...]) -> np.ndarray:
    get_v = poi_model.get_value
    return np.fromiter((get_v(v) for v in vids), dtype=np.float64, count=len(vids)).reshape(shape)


def _get_con_duals(poi_model, cids: List[Any], shape: Tuple[int, ...]) -> np.ndarray:
    get_d = poi_model.get_constraint_dual
    return np.fromiter((get_d(c) for c in cids), dtype=np.float64, count=len(cids)).reshape(shape)


def _apply_solver_params(pf_model: Any, solver_params: Optional[Dict[str, Any]]) -> None:
    """Apply every ``key -> value`` pair in *solver_params* to ``pf_model.params``."""
    if not solver_params:
        return
    for key, val in solver_params.items():
        setattr(pf_model.params, key, val)


# ===========================================================================
# Pyoframe West linear model container and builder
# ===========================================================================

class PyoframeWestModel:
    """Container holding a Pyoframe LP model and fast PyOptInterface handles.

    Returned by :func:`build_west_linear_pyoframe`. Exposes the underlying
    :class:`pyoframe.Model` via :attr:`model`, plus helpers to update horizon
    parameters in place (when ``persistent=True``), solve, and extract primal
    and dual solutions.
    """

    def __init__(
        self,
        pf_model: Any,
        static_index: _WestStaticIndex,
        horizon_hours: int,
        solver_name: str,
        persistent: bool,
        *,
        th_vids: List[Any],
        hy_vids: List[Any],
        vre_vids: List[Any],
        s_vids: List[Any],
        theta_vids: List[Any],
        flow_vids: List[Any],
        soc_vids: List[Any],
        ch_vids: List[Any],
        dis_vids: List[Any],
        bus_bal_cids: List[Any],
        ramp_dn_cids: List[Any],
        hydro_total_cids: List[Any],
        soc_bal_t0_cids: List[Any],
    ) -> None:
        _, _, poi = _import_pyoframe()
        self.model = pf_model
        self.static = static_index
        self.horizon_hours = horizon_hours
        self.solver_name = solver_name
        self.persistent = persistent

        self._poi = poi
        self._const_var = poi.VariableIndex(0)

        self._th_vids = th_vids
        self._hy_vids = hy_vids
        self._vre_vids = vre_vids
        self._s_vids = s_vids
        self._theta_vids = theta_vids
        self._flow_vids = flow_vids
        self._soc_vids = soc_vids
        self._ch_vids = ch_vids
        self._dis_vids = dis_vids

        self._bus_bal_cids = bus_bal_cids
        self._ramp_dn_cids = ramp_dn_cids
        self._hydro_total_cids = hydro_total_cids
        self._soc_bal_t0_cids = soc_bal_t0_cids

    @property
    def n_vars(self) -> int:
        """Number of decision variables in the LP."""
        return int(self.model.poi.number_of_variables())

    @property
    def n_constrs(self) -> int:
        """Number of linear constraints in the LP."""
        return int(self.model.poi.number_of_constraints(self._poi.ConstraintType.Linear))

    def update_from_arrays(self, harrays: _HorizonArrays) -> None:
        """Update costs, column bounds, and constraint RHS values in place.

        Intended for persistent models (``persistent=True``).
        """
        if not self.persistent:
            raise RuntimeError(
                "update_from_arrays() can only be called on a persistent PyoframeWestModel."
            )
        H = self.horizon_hours
        idx = self.static
        poi_m = self.model.poi

        # Bus balance RHS: net_demand [H, B]
        _set_eq_con_rhs(poi_m, self._bus_bal_cids, harrays.net_demand.reshape(-1))

        # Thermal costs, column bounds, and t >= 1 ramp-down RHS
        n_th = len(idx.thermal_gens)
        if n_th:
            cost_flat = np.tile(harrays.th_cost, H)
            _set_obj_coeffs(poi_m, self._th_vids, cost_flat)
            _set_var_bounds_1d(poi_m, self._th_vids, harrays.th_lb.reshape(-1), harrays.th_ub.reshape(-1))
            if H > 1:
                _set_le_con_rhs_via_const(
                    poi_m,
                    self._ramp_dn_cids,
                    harrays.th_ramp_dn_rhs_t_gt_0.reshape(-1),
                    self._const_var,
                )

        # Hydro bounds and total budget
        n_hy = len(idx.hydro_gens)
        if n_hy:
            _set_var_bounds_1d(poi_m, self._hy_vids, harrays.hy_lb.reshape(-1), harrays.hy_ub.reshape(-1))
            _set_le_con_rhs_via_const(poi_m, self._hydro_total_cids, harrays.hy_total, self._const_var)

        # VRE availability bounds
        if idx.vre_gens:
            _set_var_bounds_1d(poi_m, self._vre_vids, None, harrays.vre_ub.reshape(-1), lb_scalar=0.0)

        # Storage hour-1 initial SoC and headroom/energy bounds
        n_st = len(idx.storage_units)
        if n_st:
            _set_eq_con_rhs(poi_m, self._soc_bal_t0_cids, harrays.initial_soc)
            _set_var_bounds_1d(poi_m, self._ch_vids[:n_st], None, harrays.st_ch_ub_t0, lb_scalar=0.0)
            _set_var_bounds_1d(poi_m, self._dis_vids[:n_st], None, harrays.st_dis_ub_t0, lb_scalar=0.0)

    def set_manual_inputs(
        self,
        *,
        demand: Optional[Dict[Tuple[str, int], float]] = None,
        gen_limits: Optional[Dict[Tuple[str, int], float]] = None,
        fuel_prices: Optional[Dict[str, float]] = None,
        must_run: Optional[Dict[Tuple[str, int], float]] = None,
        initial_gen: Optional[Dict[str, float]] = None,
        initial_soc: Optional[Dict[str, float]] = None,
        enforce_t1_ramp: bool = False,
    ) -> None:
        """Convenience setter for unit tests and manual single-horizon solves.

        Time indices in dicts are **1-based** (``1 .. horizon_hours``),
        matching :func:`~gridops.west.linear.build_west_linear`.
        """
        H = self.horizon_hours
        idx = self.static
        B = len(idx.buses)
        n_th = len(idx.thermal_gens)
        n_hy = len(idx.hydro_gens)
        n_vre = len(idx.vre_gens)
        n_st = len(idx.storage_units)

        dem_arr = np.zeros((H, B), dtype=np.float64)
        if demand:
            for (b, t), val in demand.items():
                dem_arr[t - 1, idx.bus_to_idx[b]] = _snap(float(val))

        mr_arr = np.broadcast_to(idx.base_must_run[None, :], (H, B)).copy()
        if must_run:
            for (b, t), val in must_run.items():
                mr_arr[t - 1, idx.bus_to_idx[b]] = _snap(float(val))

        fp_arr = np.zeros(n_th, dtype=np.float64)
        if fuel_prices:
            for g, val in fuel_prices.items():
                if g in idx.th_to_idx:
                    fp_arr[idx.th_to_idx[g]] = _snap(float(val))
        th_cost = idx.th_heat_rate * fp_arr + idx.th_var_om

        gen_cap = np.broadcast_to(idx.th_maxcap[None, :], (H, n_th)).copy()
        if gen_limits:
            for (g, t), val in gen_limits.items():
                if g in idx.th_to_idx:
                    gen_cap[t - 1, idx.th_to_idx[g]] = _snap(float(val))

        init_g = np.zeros(n_th, dtype=np.float64)
        if initial_gen:
            for g, val in initial_gen.items():
                if g in idx.th_to_idx:
                    init_g[idx.th_to_idx[g]] = max(0.0, _snap(float(val)))

        th_lb = np.zeros((H, n_th), dtype=np.float64)
        th_ub = gen_cap.copy()
        if enforce_t1_ramp and n_th:
            th_ub[0, :] = np.minimum(th_ub[0, :], init_g + idx.th_ramp)
            th_lb[0, :] = np.maximum(0.0, init_g - idx.th_ramp)

        ramp_dn_rhs = (
            np.broadcast_to(idx.th_ramp[None, :], (H - 1, n_th)).copy()
            if (H > 1 and n_th)
            else np.empty((max(0, H - 1), n_th), dtype=np.float64)
        )

        init_s = idx.st_min_soc.copy()
        if initial_soc:
            for s, val in initial_soc.items():
                if s in idx.st_to_idx:
                    init_s[idx.st_to_idx[s]] = float(val)

        st_ch_ub_t0 = (
            np.minimum(idx.st_charge_rate, (idx.st_max_soc - init_s) / idx.st_charge_eff)
            if n_st else np.empty(0, dtype=np.float64)
        )
        st_dis_ub_t0 = (
            np.minimum(idx.st_discharge_rate, (init_s - idx.st_min_soc) * idx.st_discharge_eff)
            if n_st else np.empty(0, dtype=np.float64)
        )

        harrays = _HorizonArrays(
            horizon_hours=H,
            demand=dem_arr,
            must_run=mr_arr,
            net_demand=dem_arr - mr_arr,
            th_cost=th_cost,
            th_lb=th_lb,
            th_ub=th_ub,
            th_ramp_dn_rhs_t_gt_0=ramp_dn_rhs,
            hy_lb=np.zeros((H, n_hy), dtype=np.float64),
            hy_ub=np.broadcast_to(idx.hy_maxcap[None, :], (H, n_hy)).copy() if n_hy else np.empty((H, 0)),
            hy_total=idx.hy_maxcap * H if n_hy else np.empty(0),
            vre_ub=np.zeros((H, n_vre), dtype=np.float64),
            initial_soc=init_s,
            st_ch_ub_t0=st_ch_ub_t0,
            st_dis_ub_t0=st_dis_ub_t0,
        )
        self.update_from_arrays(harrays)

    def solve(self) -> Any:
        """Optimize the LP and return the PyOptInterface ``TerminationStatus``."""
        self.model.optimize()
        return self.model.attr.TerminationStatus

    def is_optimal(self, status: Any) -> bool:
        """Return ``True`` if *status* indicates an optimal LP solution."""
        return status == self._poi.TerminationStatusCode.OPTIMAL

    def extract_solution(self) -> Dict[str, np.ndarray]:
        """Extract all primal variable values and bus-balance duals as NumPy arrays."""
        H = self.horizon_hours
        idx = self.static
        poi_m = self.model.poi

        B = len(idx.buses)
        L = len(idx.lines)
        S = len(idx.storage_units)
        n_th = len(idx.thermal_gens)
        n_hy = len(idx.hydro_gens)
        n_vre = len(idx.vre_gens)

        return {
            "mwh_th": _get_var_values(poi_m, self._th_vids, (H, n_th)) if n_th else np.empty((H, 0)),
            "mwh_hy": _get_var_values(poi_m, self._hy_vids, (H, n_hy)) if n_hy else np.empty((H, 0)),
            "mwh_vre": _get_var_values(poi_m, self._vre_vids, (H, n_vre)) if n_vre else np.empty((H, 0)),
            "slack": _get_var_values(poi_m, self._s_vids, (H, B)),
            "theta": _get_var_values(poi_m, self._theta_vids, (H, B)),
            "duals": _get_con_duals(poi_m, self._bus_bal_cids, (H, B)),
            "flow": _get_var_values(poi_m, self._flow_vids, (H, L)) if L else np.empty((H, 0)),
            "soc": _get_var_values(poi_m, self._soc_vids, (H, S)) if S else np.empty((H, 0)),
            "charge": _get_var_values(poi_m, self._ch_vids, (H, S)) if S else np.empty((H, 0)),
            "discharge": _get_var_values(poi_m, self._dis_vids, (H, S)) if S else np.empty((H, 0)),
        }


def _construct_pyoframe_model(
    idx: _WestStaticIndex,
    horizon_hours: int,
    solver_name: str,
    solver_params: Optional[Dict[str, Any]],
    *,
    persistent: bool,
    harrays: Optional[_HorizonArrays] = None,
) -> PyoframeWestModel:
    """Construct the Pyoframe LP for the Western Interconnection linear dispatch."""
    pl, pf, poi = _import_pyoframe()

    if solver_name not in PYOFRAME_SUPPORTED_SOLVERS:
        raise AssertionError(
            f"Solver '{solver_name}' is not supported by the 'pyoframe' backend. "
            f"Choose from: {PYOFRAME_SUPPORTED_SOLVERS}"
        )

    H = horizon_hours
    n_th = len(idx.thermal_gens)
    n_hy = len(idx.hydro_gens)
    n_vre = len(idx.vre_gens)
    n_lines = len(idx.lines)
    n_st = len(idx.storage_units)

    hours_df = pl.DataFrame({"t": np.arange(H, dtype=np.int32)})
    silent = _should_silence_solver(solver_params)

    with _pyoframe_silent_context(silent):
        m = pf.Model(solver_name, print_uses_variable_names=False)
        _apply_solver_params(m, solver_params)

        # -------------------------------------------------------------------
        # Decision variables and column bounds
        # -------------------------------------------------------------------
        m.s = pf.Variable(hours_df, idx.buses_df, lb=0)
        s_vids = _ordered_var_indices(m.s, ["t", "b"], poi)

        m.theta = pf.Variable(hours_df, idx.buses_df, lb=-THETA_BOUND, ub=THETA_BOUND)
        theta_vids = _ordered_var_indices(m.theta, ["t", "b"], poi)
        if idx.ref_bus_idx is not None:
            ref_vids = [
                poi.VariableIndex(i)
                for i in m.theta.data.filter(pl.col("b") == idx.ref_bus_idx)["__variable_id"].to_list()
            ]
            _set_var_bounds_1d(m.poi, ref_vids, np.zeros(H), np.zeros(H))

        th_vids: List[Any] = []
        if n_th:
            m.mwh_th = pf.Variable(hours_df, idx.th_df, lb=0)
            th_vids = _ordered_var_indices(m.mwh_th, ["t", "g"], poi)
            if harrays is not None:
                _set_var_bounds_1d(m.poi, th_vids, harrays.th_lb.reshape(-1), harrays.th_ub.reshape(-1))
            else:
                _set_var_bounds_1d(m.poi, th_vids, None, np.tile(idx.th_maxcap, H), lb_scalar=0.0)

        hy_vids: List[Any] = []
        if n_hy:
            m.mwh_hy = pf.Variable(hours_df, idx.hy_df, lb=0)
            hy_vids = _ordered_var_indices(m.mwh_hy, ["t", "h"], poi)
            if harrays is not None:
                _set_var_bounds_1d(m.poi, hy_vids, harrays.hy_lb.reshape(-1), harrays.hy_ub.reshape(-1))
            else:
                _set_var_bounds_1d(m.poi, hy_vids, None, np.tile(idx.hy_maxcap, H), lb_scalar=0.0)

        vre_vids: List[Any] = []
        if n_vre:
            m.mwh_vre = pf.Variable(hours_df, idx.vre_df, lb=0)
            vre_vids = _ordered_var_indices(m.mwh_vre, ["t", "v"], poi)
            if harrays is not None:
                _set_var_bounds_1d(m.poi, vre_vids, None, harrays.vre_ub.reshape(-1), lb_scalar=0.0)
            else:
                _set_var_bounds_1d(m.poi, vre_vids, None, np.zeros(H * n_vre), lb_scalar=0.0)

        flow_vids: List[Any] = []
        if n_lines:
            m.flow = pf.Variable(hours_df, idx.lines_df)
            flow_vids = _ordered_var_indices(m.flow, ["t", "l"], poi)
            lim_tile = np.tile(idx.line_flow_lim, H)
            _set_var_bounds_1d(m.poi, flow_vids, -lim_tile, lim_tile)

            m.dummy_flow = pf.Variable(hours_df, idx.lines_df, lb=0)

        soc_vids: List[Any] = []
        ch_vids: List[Any] = []
        dis_vids: List[Any] = []
        if n_st:
            m.soc = pf.Variable(hours_df, idx.st_df)
            soc_vids = _ordered_var_indices(m.soc, ["t", "s"], poi)
            _set_var_bounds_1d(
                m.poi, soc_vids, np.tile(idx.st_min_soc, H), np.tile(idx.st_max_soc, H)
            )

            m.charge = pf.Variable(hours_df, idx.st_df, lb=0)
            ch_vids = _ordered_var_indices(m.charge, ["t", "s"], poi)
            ch_ub = np.tile(idx.st_charge_rate, H)
            if harrays is not None:
                ch_ub[:n_st] = harrays.st_ch_ub_t0
            _set_var_bounds_1d(m.poi, ch_vids, None, ch_ub, lb_scalar=0.0)

            m.discharge = pf.Variable(hours_df, idx.st_df, lb=0)
            dis_vids = _ordered_var_indices(m.discharge, ["t", "s"], poi)
            dis_ub = np.tile(idx.st_discharge_rate, H)
            if harrays is not None:
                dis_ub[:n_st] = harrays.st_dis_ub_t0
            _set_var_bounds_1d(m.poi, dis_vids, None, dis_ub, lb_scalar=0.0)

        # -------------------------------------------------------------------
        # Objective function
        # -------------------------------------------------------------------
        obj = SLACK_PENALTY * m.s.sum()
        if n_th:
            if harrays is not None and not persistent:
                cost_df = pl.DataFrame({"g": np.arange(n_th, dtype=np.int32), "c": harrays.th_cost})
                obj = obj + (cost_df * m.mwh_th).sum()
            else:
                # Persistent model updates thermal cost coefficients via POI before each solve
                obj = obj + 0.0 * m.mwh_th.sum()
        if n_hy:
            obj = obj + RENEWABLE_GEN_COST * m.mwh_hy.sum()
        if n_vre:
            obj = obj + RENEWABLE_GEN_COST * m.mwh_vre.sum()
        if n_lines:
            obj = obj + DUMMY_FLOW_PENALTY * m.dummy_flow.sum()
        if n_st:
            obj = obj + STORAGE_COST * (m.charge.sum() + m.discharge.sum())
        m.minimize = obj

        # -------------------------------------------------------------------
        # Bus power balance (all variables on LHS -> consistent +LMP duals)
        # -------------------------------------------------------------------
        bus_lhs = m.s
        if n_th and idx.th_bus_map is not None:
            bus_lhs = bus_lhs | m.mwh_th.map(idx.th_bus_map)
        if n_hy and idx.hy_bus_map is not None:
            bus_lhs = bus_lhs | m.mwh_hy.map(idx.hy_bus_map)
        if n_vre and idx.vre_bus_map is not None:
            bus_lhs = bus_lhs | m.mwh_vre.map(idx.vre_bus_map)
        if n_lines and idx.line_bus_coeff_df is not None:
            flow_out = (m.flow.drop_extras() * pf.Param(idx.line_bus_coeff_df)).sum("l")
            bus_lhs = bus_lhs | (-flow_out)
        if n_st and idx.st_bus_map is not None:
            bus_lhs = bus_lhs | (-m.charge.map(idx.st_bus_map)) | m.discharge.map(idx.st_bus_map)

        if persistent or harrays is None:
            # Build with == 0 (no CONST_TERM) so POI set_normalized_rhs updates cleanly
            m.bus_balance = bus_lhs == 0
        else:
            net_dem_df = _grid_df(pl, H, len(idx.buses), "b", "d", harrays.net_demand)
            m.bus_balance = bus_lhs == net_dem_df
        bus_bal_cids = _ordered_con_indices(m.bus_balance, ["t", "b"], poi)

        # -------------------------------------------------------------------
        # DC power flow and absolute-value dummy flow constraints
        # -------------------------------------------------------------------
        if n_lines:
            if idx.line_bus_coeff_df is not None:
                delta_theta = (m.theta.drop_extras() * pf.Param(idx.line_bus_coeff_df)).sum("b")
                m.dc_flow = (idx.line_react_df * m.flow).drop_extras() - PU_BASE_MVA * delta_theta == 0
            else:
                m.dc_flow = idx.line_react_df * m.flow == 0
            m.dummy_flow_pos = m.flow - m.dummy_flow <= 0
            m.dummy_flow_neg = -m.flow - m.dummy_flow <= 0

        # -------------------------------------------------------------------
        # Thermal ramp constraints for t >= 1 (hour-1 ramps are column bounds)
        # -------------------------------------------------------------------
        ramp_dn_cids: List[Any] = []
        if n_th and H > 1:
            g_curr = m.mwh_th.filter(pl.col("t") >= 1)
            g_prev = m.mwh_th.filter(pl.col("t") < H - 1).with_columns(pl.col("t") + 1)
            m.ramp_up = g_curr - g_prev <= pf.Param(idx.th_ramp_df).over("t")
            if persistent or harrays is None:
                # Strictly nonzero placeholder RHS pre-allocates CONST_TERM in CSC col 0
                init_dn_df = pl.DataFrame({
                    "g": np.arange(n_th, dtype=np.int32),
                    "rhs": np.maximum(idx.th_ramp, 1.0),
                })
                m.ramp_dn = g_prev - g_curr <= pf.Param(init_dn_df).over("t")
            else:
                dn_df = _grid_df(pl, H - 1, n_th, "g", "rhs", harrays.th_ramp_dn_rhs_t_gt_0, t_start=1)
                m.ramp_dn = g_prev - g_curr <= dn_df
            ramp_dn_cids = _ordered_con_indices(m.ramp_dn, ["t", "g"], poi)

        # -------------------------------------------------------------------
        # Hydro horizon energy budget
        # -------------------------------------------------------------------
        hydro_total_cids: List[Any] = []
        if n_hy:
            if persistent or harrays is None:
                # Strictly nonzero placeholder RHS pre-allocates CONST_TERM in CSC col 0
                m.hydro_total = m.mwh_hy.sum("t") <= 1.0
            else:
                ht_df = pl.DataFrame({"h": np.arange(n_hy, dtype=np.int32), "ht": harrays.hy_total})
                m.hydro_total = m.mwh_hy.sum("t") <= ht_df
            hydro_total_cids = _ordered_con_indices(m.hydro_total, ["h"], poi)

        # -------------------------------------------------------------------
        # Storage operational constraints
        # -------------------------------------------------------------------
        soc_bal_t0_cids: List[Any] = []
        if n_st:
            # t = 0 SoC balance (hour-1 MaxCharge/MaxDischarge are column bounds)
            soc0_lhs = (
                m.soc.filter(pl.col("t") == 0)
                - idx.st_effc_df * m.charge.filter(pl.col("t") == 0)
                + idx.st_inv_effd_df * m.discharge.filter(pl.col("t") == 0)
            )
            if persistent or harrays is None:
                m.soc_bal_t0 = soc0_lhs == 0
            else:
                init_soc_df = pl.DataFrame({
                    "t": np.zeros(n_st, dtype=np.int32),
                    "s": np.arange(n_st, dtype=np.int32),
                    "soc0": harrays.initial_soc,
                })
                m.soc_bal_t0 = soc0_lhs == init_soc_df
            soc_bal_t0_cids = _ordered_con_indices(m.soc_bal_t0, ["s"], poi)

            # t >= 1 SoC balance, MaxCharge, MaxDischarge
            if H > 1:
                soc_curr = m.soc.filter(pl.col("t") >= 1)
                soc_prev = m.soc.filter(pl.col("t") < H - 1).with_columns(pl.col("t") + 1)
                ch_curr = m.charge.filter(pl.col("t") >= 1)
                dis_curr = m.discharge.filter(pl.col("t") >= 1)

                m.soc_bal = (
                    soc_curr
                    - soc_prev
                    - idx.st_effc_df * ch_curr
                    + idx.st_inv_effd_df * dis_curr
                    == 0
                )
                m.max_charge = (
                    ch_curr + idx.st_inv_effc_df * soc_prev
                    <= pf.Param(idx.st_max_soc_over_effc_df).over("t")
                )
                m.max_discharge = (
                    dis_curr - (idx.st_effd_df * soc_prev)
                    <= pf.Param(idx.st_neg_min_soc_times_effd_df).over("t")
                )

            # Joint charge/discharge power limit (all hours)
            m.sim_charge_discharge = (
                m.discharge + idx.st_ratio_df * m.charge
                <= pf.Param(idx.st_dr_df).over("t")
            )

    wrapper = PyoframeWestModel(
        pf_model=m,
        static_index=idx,
        horizon_hours=H,
        solver_name=solver_name,
        persistent=persistent,
        th_vids=th_vids,
        hy_vids=hy_vids,
        vre_vids=vre_vids,
        s_vids=s_vids,
        theta_vids=theta_vids,
        flow_vids=flow_vids,
        soc_vids=soc_vids,
        ch_vids=ch_vids,
        dis_vids=dis_vids,
        bus_bal_cids=bus_bal_cids,
        ramp_dn_cids=ramp_dn_cids,
        hydro_total_cids=hydro_total_cids,
        soc_bal_t0_cids=soc_bal_t0_cids,
    )

    if persistent and harrays is not None:
        wrapper.update_from_arrays(harrays)

    return wrapper


def build_west_linear_pyoframe(
    data: Dict[str, Any],
    horizon_hours: int = 24,
    solver_name: str = "highs",
    solver_params: Optional[Dict[str, Any]] = None,
    persistent: bool = True,
) -> PyoframeWestModel:
    """Build and return a :class:`PyoframeWestModel` for the U.S. Western
    Interconnection linear economic dispatch problem.

    This is the Pyoframe counterpart to
    :func:`~gridops.west.linear.build_west_linear`. It accepts the same
    ``sim_data`` dictionary returned by
    :func:`~gridops.west.launch.load_simulation_data` (or minimal synthetic
    dictionaries used in unit tests).

    Parameters
    ----------
    data:
        Data dictionary returned by
        :func:`~gridops.west.launch.load_simulation_data`.
    horizon_hours:
        Number of hours in each optimization horizon. Default 24.
    solver_name:
        Pyoframe solver name. One of ``"highs"``, ``"gurobi"``, ``"copt"``,
        ``"mosek"``, or ``"ipopt"``. Default ``"highs"``.
    solver_params:
        Optional dict of solver option name -> value pairs applied directly
        to ``model.params``.
    persistent:
        If ``True`` (default), construct the LP so horizon parameters can be
        updated in place via :meth:`PyoframeWestModel.update_from_arrays` or
        :meth:`PyoframeWestModel.set_manual_inputs`.

    Returns
    -------
    PyoframeWestModel
        Wrapper holding the constructed :class:`pyoframe.Model` and
        PyOptInterface handles.
    """
    idx = _build_static_index(data)
    return _construct_pyoframe_model(
        idx=idx,
        horizon_hours=horizon_hours,
        solver_name=solver_name,
        solver_params=solver_params,
        persistent=persistent,
        harrays=None,
    )


# ===========================================================================
# Main Pyoframe launch function
# ===========================================================================

def west_linear_pyoframe(
    config_file: Union[str, None],
    solver_name: str = "highs",
    solver_params: Union[None, dict] = None,
    warmstart: bool = False,
    n_days: int = 365,
    horizon_hours: int = 24,
    restart_day: Union[None, int] = None,
    save_restart_file: bool = True,
    break_run: bool = False,
    restart_write_frequency: int = 30,
    fresh_start: bool = False,
    clear_restart: bool = True,
    **kwargs,
) -> int:
    """Run the U.S. Western Interconnection economic dispatch model using Pyoframe.

    Drop-in Pyoframe counterpart to :func:`~gridops.west.launch.west_linear`.
    Writes the exact same eight Parquet output files and
    ``solver_parameters.json`` audit file.

    Parameters
    ----------
    config_file:
        Path to the YAML model configuration file.
    solver_name:
        Pyoframe solver name. One of ``"highs"``, ``"gurobi"``, ``"copt"``,
        ``"mosek"``, or ``"ipopt"``. Default ``"highs"``.
    solver_params:
        Dict of solver options (option_name -> value). ``None`` = solver
        built-in defaults.
    warmstart:
        If ``True``, build one persistent Pyoframe model and update it in
        place across horizons so the solver reuses its previous basis. If
        ``False`` (default), build a fresh Pyoframe model per horizon for
        fastest cold-start performance and lowest memory usage.
    n_days:
        Total number of simulation days to process. Default 365.
    horizon_hours:
        Length of each optimization horizon in hours. Default 24.
    restart_day:
        Specific day whose restart file should be used as the starting point.
        ``None`` = use the latest available restart file (or start fresh).
    save_restart_file:
        If ``True``, write a restart file periodically. Default ``True``.
    break_run:
        If ``True``, run exactly one horizon and return (used by retry mode).
        Default ``False``.
    restart_write_frequency:
        Write a restart file every this many solved horizons. Default 30.
    fresh_start:
        If ``True``, delete all existing restart files before starting.
        Default ``False``.
    clear_restart:
        If ``True``, delete all restart files after all *n_days* complete
        successfully. Default ``True``.
    **kwargs:
        Extra keyword arguments forwarded to
        :func:`~gridops.configuration.generate_config`.

    Returns
    -------
    int
        The 1-based index of the last successfully solved day.

    Raises
    ------
    ImportError
        If ``pyoframe`` is not installed.
    RuntimeError
        If the solver fails to reach optimality or produces negative
        generation.
    AssertionError
        If *solver_name* is unsupported or *n_days* is less than the implied
        start day from the restart file.
    """
    _import_pyoframe()

    if solver_name not in PYOFRAME_SUPPORTED_SOLVERS:
        raise AssertionError(
            f"Solver '{solver_name}' is not supported by the 'pyoframe' backend. "
            f"Choose from: {PYOFRAME_SUPPORTED_SOLVERS}"
        )

    log = logging.getLogger(__name__)
    log.info(
        "Preparing the U.S. Western Interconnection economic dispatch simulation (backend=pyoframe)."
    )

    # -------------------------------------------------------------------
    # Configuration
    # -------------------------------------------------------------------
    config = configuration.generate_config(config_file=config_file, **kwargs)
    os.makedirs(config.restart_file_directory, exist_ok=True)

    if fresh_start:
        clear_restart_files(config.restart_file_directory)
        log.info("fresh_start=True - All prior restart files deleted.")

    log.info(f"Solver (pyoframe): {solver_name}")
    if solver_params:
        for key, val in solver_params.items():
            log.info(f" Solver option: {key} = {val}")

    # -------------------------------------------------------------------
    # Total horizons
    # -------------------------------------------------------------------
    n_total_hours = n_days * 24
    n_horizons = n_total_hours // horizon_hours

    # -------------------------------------------------------------------
    # Restart or fresh start
    # -------------------------------------------------------------------
    restart_file = get_restart_file(
        dir=config.restart_file_directory,
        day=restart_day,
    )

    mwh: List = []
    flow: List = []
    slack: List = []
    vlt_angle: List = []
    duals: List = []
    charge: List = []
    discharge: List = []
    soc: List = []
    solver_parameters: Dict[int, Any] = {}

    if restart_file is None:
        log.info("No restart file found - Starting from the first horizon.")
        start_horizon = 0
        sim_data = load_simulation_data(config)
        sim_data["initial_gen"] = {}
        sim_data["initial_soc"] = {
            s: sim_data["storage_params"][s]["min_SoC"]
            for s in sim_data["storage_units"]
        }
        restart_data = None
    else:
        log.info(f"Loading restart file: {restart_file}")
        with open(restart_file, "rb") as fh:
            restart_data = cloudpickle.load(fh)

        if restart_data.get("backend") != "pyoframe" and "model" in restart_data:
            raise ValueError(
                "Restart file was created with the 'pyomo' backend and cannot be "
                "loaded by backend='pyoframe'. Use fresh_start=True or backend='pyomo'."
            )

        mwh = restart_data["mwh"]
        flow = restart_data["flow"]
        slack = restart_data["slack"]
        vlt_angle = restart_data["vlt_angle"]
        duals = restart_data["duals"]
        charge = restart_data["charge"]
        discharge = restart_data["discharge"]
        soc = restart_data["soc"]
        sim_data = restart_data["sim_data"]
        solver_parameters = restart_data["solver_parameters"]

        last_day = restart_data["day"]
        start_horizon = (last_day * 24) // horizon_hours
        log.info(f"Resuming from horizon {start_horizon} (after day {last_day}).")

    start_day = (start_horizon * horizon_hours) // 24 + 1
    if n_days < start_day:
        raise AssertionError(
            f"n_days ({n_days}) must be >= the start day ({start_day}). "
            "n_days represents the last calendar day to process."
        )

    # -------------------------------------------------------------------
    # Build static topology index and initial state vectors
    # -------------------------------------------------------------------
    idx = _build_static_index(sim_data)

    initial_gen_dict = sim_data.get("initial_gen", {})
    initial_gen = np.array(
        [max(0.0, float(initial_gen_dict.get(g, 0.0))) for g in idx.thermal_gens],
        dtype=np.float64,
    )
    initial_soc_dict = sim_data.get("initial_soc", {})
    initial_soc = np.array(
        [float(initial_soc_dict.get(s, idx.st_min_soc[i])) for i, s in enumerate(idx.storage_units)],
        dtype=np.float64,
    )

    # Persistent Pyoframe model is built once only when warmstart=True
    persistent_model: Optional[PyoframeWestModel] = None
    if warmstart:
        persistent_model = _construct_pyoframe_model(
            idx=idx,
            horizon_hours=horizon_hours,
            solver_name=solver_name,
            solver_params=solver_params,
            persistent=True,
            harrays=None,
        )

    # -------------------------------------------------------------------
    # Horizon loop
    # -------------------------------------------------------------------
    last_solved_horizon = start_horizon - 1

    for horizon_idx in range(start_horizon, n_horizons):
        current_day = (horizon_idx * horizon_hours) // 24 + 1

        log.info(
            f"Horizon {horizon_idx + 1} / {n_horizons}  "
            f"(day {current_day}, hours {horizon_idx * horizon_hours + 1}-{(horizon_idx + 1) * horizon_hours})"
        )

        solver_parameters[horizon_idx] = solver_params

        log.info(f"Horizon {horizon_idx}: Preparing parameters.")
        harrays = _slice_horizon_arrays(
            idx=idx,
            horizon_idx=horizon_idx,
            horizon_hours=horizon_hours,
            initial_gen=initial_gen,
            initial_soc=initial_soc,
            enforce_t1_ramp=(horizon_idx > 0),
        )

        if warmstart and persistent_model is not None:
            active_model = persistent_model
            active_model.update_from_arrays(harrays)
        else:
            active_model = _construct_pyoframe_model(
                idx=idx,
                horizon_hours=horizon_hours,
                solver_name=solver_name,
                solver_params=solver_params,
                persistent=False,
                harrays=harrays,
            )

        # ---------------------------------------------------------------
        # Solve
        # ---------------------------------------------------------------
        log.info(f"Horizon {horizon_idx}: Starting optimization.")
        try:
            term_status = active_model.solve()
        except Exception as solve_err:
            log.error(f"Horizon {horizon_idx}: Solver raised an error - {solve_err}")
            if save_restart_file and restart_data is not None:
                write_restart_file(
                    dir=config.restart_file_directory,
                    day=current_day - 1,
                    restart_data=restart_data,
                )
            raise RuntimeError(
                f"Optimization failed at horizon {horizon_idx} "
                f"(day {current_day}): {solve_err}"
            ) from solve_err

        if not active_model.is_optimal(term_status):
            log.error(f"Horizon {horizon_idx} failed - Termination: {term_status}.")
            if save_restart_file and restart_data is not None:
                write_restart_file(
                    dir=config.restart_file_directory,
                    day=current_day - 1,
                    restart_data=restart_data,
                )
            raise RuntimeError(
                f"Optimization failed at horizon {horizon_idx} "
                f"(day {current_day}) with termination '{term_status}'."
            )

        log.info(f"Horizon {horizon_idx}: Optimization complete.")

        # ---------------------------------------------------------------
        # Extract results (with integrated negative-generation check)
        # ---------------------------------------------------------------
        sol = active_model.extract_solution()
        abs_hour_offset = horizon_idx * horizon_hours

        # Negative-generation sanity check across all generator types
        has_negative_gen = False
        for arr, names in (
            (sol["mwh_th"], idx.thermal_gens),
            (sol["mwh_hy"], idx.hydro_gens),
            (sol["mwh_vre"], idx.vre_gens),
        ):
            if arr.size and np.any(arr < -1e-3):
                has_negative_gen = True
                neg_t, neg_g = np.where(arr < -1e-3)
                for ti, gi in zip(neg_t, neg_g):
                    log.error(
                        f"Negative generation: mwh[{names[gi]}, {ti + 1}] = "
                        f"{arr[ti, gi]:.6f} at horizon {horizon_idx}."
                    )

        if has_negative_gen:
            if save_restart_file and restart_data is not None:
                write_restart_file(
                    dir=config.restart_file_directory,
                    day=current_day - 1,
                    restart_data=restart_data,
                )
            raise RuntimeError(
                f"Negative generation detected at horizon {horizon_idx} "
                f"(day {current_day})."
            )

        # Must-run (nuclear) output rows (matching launch.py order and format)
        mr_mat = harrays.must_run
        for bi in idx.must_run_bus_indices:
            label = f"{idx.buses[bi]}{MUST_RUN_NAME_SUFFIX}"
            col = mr_mat[:, bi].tolist()
            for t_idx, val in enumerate(col):
                mwh.append((label, MUST_RUN_TYPE, abs_hour_offset + t_idx + 1, val))

        # Generator dispatch rows: Thermal -> Hydro -> VRE (matching Pyomo Generators order)
        if idx.thermal_gens:
            th_vals = sol["mwh_th"]
            for gi, (g, ftype) in enumerate(zip(idx.thermal_gens, idx.thermal_types)):
                col = th_vals[:, gi].tolist()
                for t_idx, val in enumerate(col):
                    mwh.append((g, ftype, abs_hour_offset + t_idx + 1, val))

        if idx.hydro_gens:
            hy_vals = sol["mwh_hy"]
            for hi, g in enumerate(idx.hydro_gens):
                col = hy_vals[:, hi].tolist()
                for t_idx, val in enumerate(col):
                    mwh.append((g, "Hydro", abs_hour_offset + t_idx + 1, val))

        if idx.vre_gens:
            vre_vals = sol["mwh_vre"]
            for vi, (g, ftype) in enumerate(zip(idx.vre_gens, idx.vre_types)):
                col = vre_vals[:, vi].tolist()
                for t_idx, val in enumerate(col):
                    mwh.append((g, ftype, abs_hour_offset + t_idx + 1, val))

        # Node-level results: duals (LMPs), voltage angles, and slack
        duals_mat = sol["duals"]
        theta_mat = sol["theta"]
        slack_mat = sol["slack"]
        for bi, b in enumerate(idx.buses):
            d_col = duals_mat[:, bi].tolist()
            th_col = theta_mat[:, bi].tolist()
            s_col = slack_mat[:, bi].tolist()
            for t_idx in range(horizon_hours):
                abs_h = abs_hour_offset + t_idx + 1
                duals.append((b, abs_h, d_col[t_idx]))
                vlt_angle.append((b, abs_h, th_col[t_idx]))
                slack.append((b, abs_h, s_col[t_idx]))

        # Transmission line flows
        if idx.lines:
            flow_mat = sol["flow"]
            for li, l in enumerate(idx.lines):
                f_col = flow_mat[:, li].tolist()
                for t_idx, val in enumerate(f_col):
                    flow.append((l, abs_hour_offset + t_idx + 1, val))

        # Storage: SoC, charge, discharge
        if idx.storage_units:
            soc_mat = sol["soc"]
            ch_mat = sol["charge"]
            dis_mat = sol["discharge"]
            for si, s in enumerate(idx.storage_units):
                soc_col = soc_mat[:, si].tolist()
                ch_col = ch_mat[:, si].tolist()
                dis_col = dis_mat[:, si].tolist()
                for t_idx in range(horizon_hours):
                    abs_h = abs_hour_offset + t_idx + 1
                    soc.append((s, abs_h, soc_col[t_idx]))
                    charge.append((s, abs_h, ch_col[t_idx]))
                    discharge.append((s, abs_h, dis_col[t_idx]))

        # ---------------------------------------------------------------
        # Carry state variables forward to the next horizon
        # ---------------------------------------------------------------
        if idx.thermal_gens:
            initial_gen = np.maximum(0.0, _snap_array(sol["mwh_th"][horizon_hours - 1, :]))
            sim_data["initial_gen"] = {
                g: float(initial_gen[i]) for i, g in enumerate(idx.thermal_gens)
            }

        if idx.storage_units:
            raw_soc = _snap_array(sol["soc"][horizon_hours - 1, :])
            initial_soc = np.clip(raw_soc, idx.st_min_soc, idx.st_max_soc)
            sim_data["initial_soc"] = {
                s: float(initial_soc[i]) for i, s in enumerate(idx.storage_units)
            }

        last_solved_horizon = horizon_idx

        # ---------------------------------------------------------------
        # Periodic restart file (serializable state, no live C++ handles)
        # ---------------------------------------------------------------
        if save_restart_file:
            restart_data = {
                "backend":           "pyoframe",
                "mwh":               mwh,
                "flow":              flow,
                "slack":             slack,
                "vlt_angle":         vlt_angle,
                "duals":             duals,
                "charge":            charge,
                "discharge":         discharge,
                "soc":               soc,
                "sim_data":          sim_data,
                "solver_parameters": solver_parameters,
                "day":               current_day,
            }
            if (horizon_idx + 1) % restart_write_frequency == 0:
                write_restart_file(
                    dir=config.restart_file_directory,
                    day=current_day,
                    restart_data=restart_data,
                )

        log.info(f"Horizon {horizon_idx} (day {current_day}) completed.")

        if break_run:
            break

    # -------------------------------------------------------------------
    # Save outputs as Parquet files
    # -------------------------------------------------------------------
    log.info("Writing output files.")

    pd.DataFrame(vlt_angle, columns=("Node", "Time", "Value")).to_parquet(config.vlt_angle_file, index=False)
    pd.DataFrame(mwh, columns=("Generator", "Type", "Time", "Value")).to_parquet(config.mwh_file, index=False)
    pd.DataFrame(slack, columns=("Node", "Time", "Value")).to_parquet(config.slack_file, index=False)
    pd.DataFrame(flow, columns=("Line", "Time", "Value")).to_parquet(config.flow_file, index=False)
    pd.DataFrame(duals, columns=("Node", "Time", "Value")).to_parquet(config.duals_file, index=False)
    pd.DataFrame(soc, columns=("Storage", "Time", "Value")).to_parquet(config.storage_soc_file, index=False)
    pd.DataFrame(discharge, columns=("Storage", "Time", "Value")).to_parquet(config.storage_discharge_file, index=False)
    pd.DataFrame(charge, columns=("Storage", "Time", "Value")).to_parquet(config.storage_charge_file, index=False)

    write_solver_parameters(
        solver_parameter_dictionary=solver_parameters,
        solver_parameter_file=os.path.join(
            config.restart_file_directory, "solver_parameters.json"
        ),
    )

    log.info("All outputs written.")

    if clear_restart and not break_run:
        clear_restart_files(config.restart_file_directory)

    last_day = (last_solved_horizon * horizon_hours) // 24 + 1
    return last_day
