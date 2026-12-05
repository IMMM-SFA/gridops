"""Serial benchmark comparing Pyomo and Pyoframe backends on gridops v1.1.0.

Runs the bundled 2-day (48-hour, two 24-hour rolling horizons) U.S. Western
Interconnection dataset (125 buses, 786 lines, 1,696 generators, 64 storage
units) in isolated subprocesses to capture accurate stage timings, LP matrix
dimensions, peak RSS memory, and exact output parity against the bundled v1.1.0
reference outputs.

Usage
-----
    python benchmarks/benchmark_pyoframe.py
    python benchmarks/benchmark_pyoframe.py --json-out results.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import subprocess
import sys
import tempfile
import time
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "gridops" / "data"
REF_DIR = DATA_DIR / "example_outputs"


def _peak_rss_mb() -> float:
    """Return process peak resident set size in MiB."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes; Linux reports KiB
    if sys.platform == "darwin":
        return rss / (1024.0 * 1024.0)
    return rss / 1024.0


def _make_temp_config(tmp_dir: Path) -> Path:
    with open(DATA_DIR / "example_config_file.yml", encoding="utf-8") as fh:
        base_cfg = yaml.safe_load(fh)

    cfg: Dict[str, str] = {}
    for k, v in base_cfg.items():
        if v.startswith("example_inputs/"):
            cfg[k] = str(DATA_DIR / v)
        elif k == "restart_file_directory":
            cfg[k] = str(tmp_dir / "restart")
        else:
            cfg[k] = str(tmp_dir / Path(v).name)

    cfg_path = tmp_dir / "config.yml"
    with open(cfg_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh)
    return cfg_path


def _compute_daily_objectives(out_dir: Path, sim: Dict[str, Any]) -> Dict[int, float]:
    from gridops.west.linear import (
        DUMMY_FLOW_PENALTY,
        RENEWABLE_GEN_COST,
        SLACK_PENALTY,
        STORAGE_COST,
    )

    mwh = pd.read_parquet(out_dir / "mwh.parquet")
    slack = pd.read_parquet(out_dir / "slack.parquet")
    flow = pd.read_parquet(out_dir / "flow.parquet")
    ch = pd.read_parquet(out_dir / "storage_charge.parquet")
    dis = pd.read_parquet(out_dir / "storage_discharge.parquet")
    gp = sim["gen_params"]
    fp = sim["df_fuel_prices"]

    totals: Dict[int, float] = {}
    for day in (1, 2):
        h_lo, h_hi = (day - 1) * 24 + 1, day * 24
        sub = mwh[(mwh["Time"] >= h_lo) & (mwh["Time"] <= h_hi)]
        cost = 0.0
        for g, grp in sub[sub["Type"].isin(["Coal", "Oil", "Gas", "Biomass", "Geothermal"])].groupby("Generator"):
            mc = gp[g]["heat_rate"] * float(fp.iloc[day - 1][g]) + gp[g]["var_om"]
            cost += mc * grp["Value"].sum()
        cost += RENEWABLE_GEN_COST * sub[sub["Type"].isin(["Hydro", "Solar", "Wind", "OffshoreWind"])]["Value"].sum()
        cost += SLACK_PENALTY * slack[(slack["Time"] >= h_lo) & (slack["Time"] <= h_hi)]["Value"].sum()
        cost += DUMMY_FLOW_PENALTY * flow[(flow["Time"] >= h_lo) & (flow["Time"] <= h_hi)]["Value"].abs().sum()
        cost += STORAGE_COST * (
            ch[(ch["Time"] >= h_lo) & (ch["Time"] <= h_hi)]["Value"].sum()
            + dis[(dis["Time"] >= h_lo) & (dis["Time"] <= h_hi)]["Value"].sum()
        )
        totals[day] = float(cost)
    return totals


def _parity_vs_reference(out_dir: Path, sim: Dict[str, Any]) -> Dict[str, float]:
    ref_obj = _compute_daily_objectives(REF_DIR, sim)
    run_obj = _compute_daily_objectives(out_dir, sim)

    rel_d1 = abs(run_obj[1] - ref_obj[1]) / ref_obj[1]
    rel_d2 = abs(run_obj[2] - ref_obj[2]) / ref_obj[2]

    duals_ref = pd.read_parquet(REF_DIR / "duals.parquet")
    duals_run = pd.read_parquet(out_dir / "duals.parquet")
    d_m = duals_ref.merge(duals_run, on=["Node", "Time"], suffixes=("_ref", "_run"))
    lmp_abs_diff = float(np.abs(np.abs(d_m["Value_ref"]) - np.abs(d_m["Value_run"])).max())

    mwh_ref = pd.read_parquet(REF_DIR / "mwh.parquet").groupby("Type")["Value"].sum()
    mwh_run = pd.read_parquet(out_dir / "mwh.parquet").groupby("Type")["Value"].sum()
    gen_type_diff = float((mwh_ref - mwh_run).abs().max())

    slack_ref = pd.read_parquet(REF_DIR / "slack.parquet")["Value"].sum()
    slack_run = pd.read_parquet(out_dir / "slack.parquet")["Value"].sum()

    return {
        "day1_obj": run_obj[1],
        "day2_obj": run_obj[2],
        "day1_obj_rel_diff": float(rel_d1),
        "day2_obj_rel_diff": float(rel_d2),
        "lmp_max_abs_diff": lmp_abs_diff,
        "gen_by_type_max_diff_mwh": gen_type_diff,
        "slack_sum_diff_mwh": float(abs(slack_ref - slack_run)),
    }


def _run_single_worker(
    backend: str,
    solver_name: str,
    highs_solver: str,
    threads: int,
    time_limit: float,
) -> Dict[str, Any]:
    """Execute one timed, instrumented 48-hour serial run in the current process."""
    import logging

    logging.getLogger("gridops").setLevel(logging.WARNING)
    logging.getLogger().setLevel(logging.WARNING)

    import gridops as go
    from gridops.west import launch as pyo_launch
    from gridops.west import linear as pyo_linear
    from gridops.west import linear_pyoframe as pf_mod

    timings: Dict[str, float] = {
        "load_s": 0.0,
        "build_s": 0.0,
        "update_s": 0.0,
        "solve_s": 0.0,
        "extract_s": 0.0,
    }
    lp_dims: Dict[str, int] = {"n_vars": 0, "n_constrs": 0}

    # Instrument data loading
    orig_load = pyo_launch.load_simulation_data

    def _timed_load(*args, **kwargs):
        t0 = time.perf_counter()
        res = orig_load(*args, **kwargs)
        timings["load_s"] += time.perf_counter() - t0
        return res

    pyo_launch.load_simulation_data = _timed_load
    pf_mod.load_simulation_data = _timed_load

    if backend == "pyomo":
        orig_build = pyo_launch.build_west_linear
        orig_update = pyo_launch._update_horizon_params
        orig_gosolver = pyo_launch.GoSolver

        def _timed_build(*args, **kwargs):
            t0 = time.perf_counter()
            m = orig_build(*args, **kwargs)
            timings["build_s"] += time.perf_counter() - t0
            return m

        def _timed_update(*args, **kwargs):
            t0 = time.perf_counter()
            res = orig_update(*args, **kwargs)
            timings["update_s"] += time.perf_counter() - t0
            return res

        class _TimedGoSolver(orig_gosolver):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                orig_solve = self.go_solver.solve

                def _wrapped_solve(*s_args, **s_kwargs):
                    t0 = time.perf_counter()
                    r = orig_solve(*s_args, **s_kwargs)
                    timings["solve_s"] += time.perf_counter() - t0
                    if lp_dims["n_vars"] == 0:
                        try:
                            hm = self.go_solver._solver_model
                            lp = hm.getLp()
                            lp_dims["n_vars"] = int(lp.num_col_)
                            lp_dims["n_constrs"] = int(lp.num_row_)
                        except Exception:
                            pass
                    return r

                self.go_solver.solve = _wrapped_solve

        pyo_launch.build_west_linear = _timed_build
        pyo_launch._update_horizon_params = _timed_update
        pyo_launch.GoSolver = _TimedGoSolver

    else:
        orig_construct = pf_mod._construct_pyoframe_model
        orig_slice = pf_mod._slice_horizon_arrays
        orig_solve = pf_mod.PyoframeWestModel.solve
        orig_extract = pf_mod.PyoframeWestModel.extract_solution

        def _timed_construct(*args, **kwargs):
            t0 = time.perf_counter()
            w = orig_construct(*args, **kwargs)
            timings["build_s"] += time.perf_counter() - t0
            if lp_dims["n_vars"] == 0:
                lp_dims["n_vars"] = w.n_vars
                lp_dims["n_constrs"] = w.n_constrs
            return w

        def _timed_slice(*args, **kwargs):
            t0 = time.perf_counter()
            res = orig_slice(*args, **kwargs)
            timings["update_s"] += time.perf_counter() - t0
            return res

        def _timed_solve(self, *args, **kwargs):
            t0 = time.perf_counter()
            res = orig_solve(self, *args, **kwargs)
            timings["solve_s"] += time.perf_counter() - t0
            return res

        def _timed_extract(self, *args, **kwargs):
            t0 = time.perf_counter()
            res = orig_extract(self, *args, **kwargs)
            timings["extract_s"] += time.perf_counter() - t0
            return res

        pf_mod._construct_pyoframe_model = _timed_construct
        pf_mod._slice_horizon_arrays = _timed_slice
        pf_mod.PyoframeWestModel.solve = _timed_solve
        pf_mod.PyoframeWestModel.extract_solution = _timed_extract

    solver_params: Dict[str, Any] = {
        "log_to_console": False,
        "output_flag": False,
        "solver": highs_solver,
        "run_crossover": "on",
        "threads": threads,
        "time_limit": time_limit,
    }

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        cfg_path = _make_temp_config(tmp_dir)

        t_total0 = time.perf_counter()
        model = go.Model(
            region="west",
            problem="linear",
            backend=backend,
            solver_name=solver_name,
            solver_params=solver_params,
            warmstart=False,
        )
        status = "ok"
        error_msg = ""
        try:
            model.run(
                config_file=str(cfg_path),
                n_days=2,
                horizon_hours=24,
                allow_retry=False,
                fresh_start=True,
                clear_restart=True,
            )
        except Exception as exc:
            status = "error"
            error_msg = str(exc)
        total_s = time.perf_counter() - t_total0

        parity: Dict[str, float] = {}
        if status == "ok":
            sim = orig_load(go.generate_config(str(cfg_path)))
            parity = _parity_vs_reference(tmp_dir, sim)

        other_s = max(
            0.0,
            total_s - (timings["load_s"] + timings["build_s"] + timings["update_s"] + timings["solve_s"] + timings["extract_s"]),
        )

        return {
            "backend": backend,
            "solver_name": solver_name,
            "highs_solver": highs_solver,
            "threads": threads,
            "status": status,
            "error": error_msg,
            "n_vars": lp_dims["n_vars"],
            "n_constrs": lp_dims["n_constrs"],
            "load_s": round(timings["load_s"], 3),
            "build_s": round(timings["build_s"], 3),
            "update_s": round(timings["update_s"], 3),
            "solve_s": round(timings["solve_s"], 3),
            "extract_write_s": round(timings["extract_s"] + other_s, 3),
            "total_s": round(total_s, 3),
            "peak_rss_mb": round(_peak_rss_mb(), 1),
            "parity": parity,
        }


def _collect_env_metadata() -> Dict[str, Any]:
    pkgs = ["gridops", "pyomo", "highspy", "pyoframe", "pyoptinterface", "highsbox", "polars", "pandas", "numpy"]
    versions: Dict[str, str] = {}
    for p in pkgs:
        try:
            versions[p] = pkg_version(p)
        except Exception:
            versions[p] = "not installed"
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "packages": versions,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Pyomo vs Pyoframe on gridops v1.1.0 (serial 48h WECC).")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--backend", default="pyoframe")
    parser.add_argument("--solver-name", default="highs")
    parser.add_argument("--highs-solver", default="ipm")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--time-limit", type=float, default=120.0)
    parser.add_argument("--json-out", type=str, default=None, help="Optional path to write JSON benchmark results.")
    args = parser.parse_args()

    if args.worker:
        res = _run_single_worker(
            backend=args.backend,
            solver_name=args.solver_name,
            highs_solver=args.highs_solver,
            threads=args.threads,
            time_limit=args.time_limit,
        )
        print("__BENCH_JSON__" + json.dumps(res))
        return

    configs = [
        ("pyomo",    "appsi_highs", "ipm", 1),
        ("pyomo",    "appsi_highs", "ipm", 0),
        ("pyomo",    "appsi_highs", "ipx", 1),
        ("pyoframe", "highs",       "ipm", 1),
        ("pyoframe", "highs",       "ipm", 0),
        ("pyoframe", "highs",       "ipx", 1),
    ]

    meta = _collect_env_metadata()
    print("Environment:", json.dumps(meta, indent=2))
    print("\nRunning serial 48h (2 x 24h) WECC v1.1.0 benchmarks in isolated subprocesses...\n")

    results: List[Dict[str, Any]] = []
    for backend, sname, hsol, threads in configs:
        label = f"{backend:8s} | {sname:11s} | solver={hsol:3s} | threads={threads}"
        print(f"-> {label} ...", flush=True)
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--backend", backend,
            "--solver-name", sname,
            "--highs-solver", hsol,
            "--threads", str(threads),
            "--time-limit", str(args.time_limit),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        parsed = None
        for line in proc.stdout.splitlines():
            if line.startswith("__BENCH_JSON__"):
                parsed = json.loads(line[len("__BENCH_JSON__"):])
        if parsed is None:
            print(f"   FAILED (rc={proc.returncode}): {proc.stderr[-500:]}")
            continue
        results.append(parsed)
        p = parsed.get("parity", {})
        print(
            f"   status={parsed['status']} | total={parsed['total_s']:.2f}s "
            f"(load={parsed['load_s']:.2f}s, build={parsed['build_s']:.2f}s, "
            f"update={parsed['update_s']:.2f}s, solve={parsed['solve_s']:.2f}s, "
            f"extract/io={parsed['extract_write_s']:.2f}s) | "
            f"vars={parsed['n_vars']:,} constrs={parsed['n_constrs']:,} | "
            f"RSS={parsed['peak_rss_mb']:.1f} MiB | "
            f"obj_rel_d1={p.get('day1_obj_rel_diff', float('nan')):.2e}, "
            f"lmp_max={p.get('lmp_max_abs_diff', float('nan')):.2e}",
            flush=True,
        )

    payload = {"environment": meta, "results": results}
    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"\nSaved JSON results to {out_p}")

    # Summary markdown table
    print("\nSummary Table (48h Serial WECC v1.1.0, warmstart=False):")
    hdr = "| Backend | Solver | HiGHS Algo | Threads | Vars | Constrs | Build (s) | Update (s) | Solve (s) | Total (s) | Peak RSS (MiB) | Obj Rel Diff |"
    sep = "|---------|--------|------------|---------|------|---------|-----------|------------|-----------|-----------|----------------|--------------|"
    print(hdr)
    print(sep)
    for r in results:
        p = r.get("parity", {})
        rel = max(p.get("day1_obj_rel_diff", 0.0), p.get("day2_obj_rel_diff", 0.0)) if p else float("nan")
        t_lbl = "auto" if r["threads"] == 0 else str(r["threads"])
        print(
            f"| {r['backend']} | `{r['solver_name']}` | `{r['highs_solver']}` | {t_lbl} "
            f"| {r['n_vars']:,} | {r['n_constrs']:,} | {r['build_s']:.2f} | {r['update_s']:.2f} "
            f"| {r['solve_s']:.2f} | **{r['total_s']:.2f}** | {r['peak_rss_mb']:.1f} | {rel:.2e} |"
        )


if __name__ == "__main__":
    main()
