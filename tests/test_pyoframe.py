from __future__ import annotations

import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

import gridops as go
from gridops.model import Model
from gridops.solvers import PYOFRAME_SUPPORTED_SOLVERS, SUPPORTED_BACKENDS
from gridops.utilities import get_restart_file, load_solver_parameters
from gridops.west.linear import (
    DUMMY_FLOW_PENALTY,
    RENEWABLE_GEN_COST,
    SLACK_PENALTY,
    STORAGE_COST,
)
from tests.test_west_integration import _make_minimal_data

_HAS_PYOFRAME = importlib.util.find_spec("pyoframe") is not None


def _write_synthetic_dataset(root: Path, n_days: int = 2) -> str:
    """Create a complete, self-contained 3-bus synthetic gridops dataset.

    Exercises every model component:
      * 3 buses (including reference bus ``bus_100011``)
      * 2 transmission lines (one binding congestion limit to test LMP spread)
      * Coal, Gas (outage-eligible), Oil, Hydro, Solar, Wind, OffshoreWind
      * Nuclear must-run injection with hourly nuclear capacity loss
      * Outage group capacity loss + OutageAllowance ramp-down relaxation
      * 1 storage unit (battery) with charging/discharging and SoC carry-over
      * Multi-day rolling horizon (``n_days * 24`` hours)
    """
    inp = root / "inputs"
    out = root / "outputs"
    rst = root / "restart"
    inp.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    rst.mkdir(parents=True, exist_ok=True)

    buses = ["bus_100011", "bus_2", "bus_3"]
    n_hours = n_days * 24

    # Generators
    gen_rows = [
        # Coal at bus_100011 (cheap baseload, ramp-limited, outage-eligible)
        {"name": "coal_1", "typ": "Coal", "node": "bus_100011", "maxcap": 180.0, "mincap": 0.0,
         "heat_rate": 10.0, "var_om": 2.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 60.0, "minup": 1.0, "mindn": 1.0},
        # Gas at bus_2 (mid-merit, outage-eligible)
        {"name": "gas_2", "typ": "Gas", "node": "bus_2", "maxcap": 150.0, "mincap": 0.0,
         "heat_rate": 7.5, "var_om": 3.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 80.0, "minup": 1.0, "mindn": 1.0},
        # Oil peaker at bus_3 (expensive, DispatchableNoOutage)
        {"name": "oil_3", "typ": "Oil", "node": "bus_3", "maxcap": 120.0, "mincap": 0.0,
         "heat_rate": 11.0, "var_om": 5.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 120.0, "minup": 1.0, "mindn": 1.0},
        # Hydro at bus_2
        {"name": "bus_2_HYDRO", "typ": "Hydro", "node": "bus_2", "maxcap": 80.0, "mincap": 0.0,
         "heat_rate": 0.0, "var_om": 0.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 80.0, "minup": 1.0, "mindn": 1.0},
        # Solar at bus_100011
        {"name": "bus_100011_SOLAR", "typ": "Solar", "node": "bus_100011", "maxcap": 50.0, "mincap": 0.0,
         "heat_rate": 0.0, "var_om": 0.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 50.0, "minup": 1.0, "mindn": 1.0},
        # Wind at bus_3
        {"name": "bus_3_WIND", "typ": "Wind", "node": "bus_3", "maxcap": 40.0, "mincap": 0.0,
         "heat_rate": 0.0, "var_om": 0.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 40.0, "minup": 1.0, "mindn": 1.0},
        # OffshoreWind at bus_3
        {"name": "bus_3_OFFWIND", "typ": "OffshoreWind", "node": "bus_3", "maxcap": 20.0, "mincap": 0.0,
         "heat_rate": 0.0, "var_om": 0.0, "no_load": 0.0, "st_cost": 0.0, "ramp": 20.0, "minup": 1.0, "mindn": 1.0},
    ]
    df_gen = pd.DataFrame(gen_rows)
    df_gen.to_csv(inp / "data_genparams.csv", index=False)

    # Generator-to-bus matrix
    gen_mat = pd.DataFrame(0, index=df_gen["name"], columns=buses)
    for row in gen_rows:
        gen_mat.loc[row["name"], row["node"]] = 1
    gen_mat.to_csv(inp / "gen_mat.csv")

    # Lines: line_12 (bus_100011 -> bus_2, high limit), line_23 (bus_2 -> bus_3, tight limit = 60 MW)
    line_to_bus = pd.DataFrame(
        [[1, -1, 0], [0, 1, -1]],
        index=["line_12", "line_23"],
        columns=buses,
    )
    line_to_bus.to_csv(inp / "line_to_bus.csv")

    line_param = pd.DataFrame(
        {"reactance": [0.05, 0.08], "limit": [250.0, 60.0]},
        index=["line_12", "line_23"],
    )
    line_param.to_csv(inp / "line_param.csv")

    # Daily hydro limits
    pd.DataFrame({"bus_2": [60.0] * n_days}).to_csv(inp / "hydro_max.csv", index=False)
    pd.DataFrame({"bus_2": [10.0] * n_days}).to_csv(inp / "hydro_min.csv", index=False)
    pd.DataFrame({"bus_2": [720.0] * n_days}).to_csv(inp / "hydro_total.csv", index=False)

    # Hourly renewable availability
    hours = np.arange(n_hours)
    solar_prof = np.maximum(0.0, 45.0 * np.sin(np.pi * (hours % 24) / 24.0))
    wind_prof = 15.0 + 10.0 * np.cos(2.0 * np.pi * hours / 24.0)
    offwind_prof = np.full(n_hours, 8.0)

    pd.DataFrame({"bus_100011": solar_prof, "bus_2": 0.0, "bus_3": 0.0}).to_csv(inp / "nodal_solar.csv", index=False)
    pd.DataFrame({"bus_100011": 0.0, "bus_2": 0.0, "bus_3": wind_prof}).to_csv(inp / "nodal_wind.csv", index=False)
    pd.DataFrame({"bus_100011": 0.0, "bus_2": 0.0, "bus_3": offwind_prof}).to_csv(inp / "nodal_offshore_wind.csv", index=False)

    # Hourly load with diurnal swing so storage arbitrages and line_23 congests during peaks
    load_b1 = 70.0 + 30.0 * np.sin(np.pi * (hours % 24) / 24.0)
    load_b2 = 95.0 + 40.0 * np.sin(np.pi * (hours % 24) / 24.0)
    load_b3 = 75.0 + 55.0 * np.sin(np.pi * (hours % 24) / 24.0)
    pd.DataFrame({"bus_100011": load_b1, "bus_2": load_b2, "bus_3": load_b3}).to_csv(inp / "nodal_load.csv", index=False)

    # Must-run (nuclear) at bus_100011
    pd.DataFrame({"bus_100011": [30.0], "bus_2": [0.0], "bus_3": [0.0]}).to_csv(inp / "must_run.csv", index=False)

    # Daily fuel prices (slightly higher on day 2 to test daily price update)
    fp_rows = []
    for d in range(n_days):
        fp_rows.append({
            "coal_1": 2.0 + 0.1 * d,
            "gas_2": 4.5 + 0.2 * d,
            "oil_3": 9.0 + 0.3 * d,
        })
    pd.DataFrame(fp_rows).to_csv(inp / "fuel_prices.csv", index=False)

    # Storage at bus_3 (helps relieve congestion on line_23 during peaks)
    # Note: 2 storage units at bus_3 so Pyomo's single-storage dual-sign quirk is not triggered,
    # allowing direct signed dual comparison between Pyomo and Pyoframe.
    st_rows = [
        {"name": "bat_3a", "s_typ": "BAT", "s_node": "bus_3", "charge_rate": 25.0, "discharge_rate": 25.0,
         "duration": 4.0, "max_SoC": 100.0, "min_SoC": 10.0, "charge_eff": 0.9, "discharge_eff": 0.9},
        {"name": "bat_3b", "s_typ": "BAT", "s_node": "bus_3", "charge_rate": 15.0, "discharge_rate": 15.0,
         "duration": 4.0, "max_SoC": 60.0, "min_SoC": 5.0, "charge_eff": 0.92, "discharge_eff": 0.92},
    ]
    pd.DataFrame(st_rows).to_csv(inp / "storage_params.csv", index=False)

    st_mat = pd.DataFrame(0, index=["bat_3a", "bat_3b"], columns=buses)
    st_mat.loc["bat_3a", "bus_3"] = 1
    st_mat.loc["bat_3b", "bus_3"] = 1
    st_mat.to_csv(inp / "storage_mat.csv")

    # Thermal generators list (includes 1 nuclear unit for nuclear loss scaling)
    pd.DataFrame({
        "Name": ["coal_1", "gas_2", "oil_3", "nuc_1"],
        "Fuel": ["Coal", "Gas", "Oil", "NUC (Nuclear)"],
    }).to_csv(inp / "thermal_gens.csv", index=False)

    # Outage groups (.npy) and hourly lost capacity (Time = 1..n_hours)
    loss_dict = {"Coal_grp": ["coal_1"], "Gas_grp": ["gas_2"]}
    np.save(inp / "gen_outage_cat.npy", loss_dict)

    coal_loss = np.zeros(n_hours)
    coal_loss[10:14] = 90.0   # Forced drop > ramp rate (60 MW/h) -> exercises OutageAllowance
    gas_loss = np.zeros(n_hours)
    gas_loss[24:28] = 40.0    # Outage across horizon boundary (hour 25 = t=1 of day 2)
    nuc_loss = np.zeros(n_hours)
    nuc_loss[12:16] = 5.0

    df_losses = pd.DataFrame(
        {"Coal_grp": coal_loss, "Gas_grp": gas_loss, "Nuclear_ovr_1000": nuc_loss},
        index=np.arange(1, n_hours + 1),
    )
    df_losses.index.name = "Time"
    df_losses.to_csv(inp / "lost_capacity.csv")

    cfg = {
        "generator_parameters_file": str(inp / "data_genparams.csv"),
        "generator_matrix_file": str(inp / "gen_mat.csv"),
        "line_to_bus_file": str(inp / "line_to_bus.csv"),
        "line_parameters_file": str(inp / "line_param.csv"),
        "daily_hydro_maximum_file": str(inp / "hydro_max.csv"),
        "daily_hydro_minimum_file": str(inp / "hydro_min.csv"),
        "daily_hydro_total_file": str(inp / "hydro_total.csv"),
        "nodal_solar_file": str(inp / "nodal_solar.csv"),
        "nodal_wind_file": str(inp / "nodal_wind.csv"),
        "nodal_offshore_wind_file": str(inp / "nodal_offshore_wind.csv"),
        "nodal_load_file": str(inp / "nodal_load.csv"),
        "must_run_file": str(inp / "must_run.csv"),
        "fuel_prices_file": str(inp / "fuel_prices.csv"),
        "storage_params_file": str(inp / "storage_params.csv"),
        "bus_to_storage_matrix_file": str(inp / "storage_mat.csv"),
        "generator_outage_file": str(inp / "gen_outage_cat.npy"),
        "thermal_generators_file": str(inp / "thermal_gens.csv"),
        "lost_capacity_file": str(inp / "lost_capacity.csv"),
        "vlt_angle_file": str(out / "vlt_angle.parquet"),
        "mwh_file": str(out / "mwh.parquet"),
        "slack_file": str(out / "slack.parquet"),
        "flow_file": str(out / "flow.parquet"),
        "duals_file": str(out / "duals.parquet"),
        "storage_soc_file": str(out / "storage_soc.parquet"),
        "storage_discharge_file": str(out / "storage_discharge.parquet"),
        "storage_charge_file": str(out / "storage_charge.parquet"),
        "restart_file_directory": str(rst),
    }
    cfg_path = root / "config.yml"
    with open(cfg_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh)
    return str(cfg_path)


def _compute_total_cost(out_dir: Path, cfg_path: str) -> float:
    """Compute exact objective cost from the 8 Parquet output files."""
    sim = go.west.launch.load_simulation_data(go.generate_config(cfg_path))
    mwh = pd.read_parquet(out_dir / "mwh.parquet")
    slack = pd.read_parquet(out_dir / "slack.parquet")
    flow = pd.read_parquet(out_dir / "flow.parquet")
    ch = pd.read_parquet(out_dir / "storage_charge.parquet")
    dis = pd.read_parquet(out_dir / "storage_discharge.parquet")
    gp = sim["gen_params"]
    fp = sim["df_fuel_prices"]

    total = 0.0
    for day in range(1, int(mwh["Time"].max()) // 24 + 1):
        h_lo, h_hi = (day - 1) * 24 + 1, day * 24
        sub = mwh[(mwh["Time"] >= h_lo) & (mwh["Time"] <= h_hi)]
        for g, grp in sub[sub["Type"].isin(["Coal", "Oil", "Gas", "Biomass", "Geothermal"])].groupby("Generator"):
            mc = gp[g]["heat_rate"] * float(fp.iloc[day - 1][g]) + gp[g]["var_om"]
            total += mc * grp["Value"].sum()
        total += RENEWABLE_GEN_COST * sub[sub["Type"].isin(["Hydro", "Solar", "Wind", "OffshoreWind"])]["Value"].sum()
    total += SLACK_PENALTY * slack["Value"].sum()
    total += DUMMY_FLOW_PENALTY * flow["Value"].abs().sum()
    total += STORAGE_COST * (ch["Value"].sum() + dis["Value"].sum())
    return float(total)


# ===========================================================================
# Tests that run unconditionally (even without pyoframe installed)
# ===========================================================================

class TestModelBackendValidation(unittest.TestCase):
    """Test Model backend selection, solver validation, and warmstart policy."""

    def test_defaults_remain_pyomo_appsi_highs(self):
        """Model defaults to backend='pyomo', solver_name='appsi_highs', warmstart=False."""
        m = Model("west", "linear")
        self.assertEqual(m.backend, "pyomo")
        self.assertEqual(m.solver_name, "appsi_highs")
        self.assertFalse(m.warmstart)

    def test_pyoframe_default_solver_is_highs(self):
        """Model with backend='pyoframe' defaults solver_name to 'highs'."""
        m = Model("west", "linear", backend="pyoframe")
        self.assertEqual(m.backend, "pyoframe")
        self.assertEqual(m.solver_name, "highs")

    def test_all_pyoframe_solvers_accepted(self):
        """Every solver in PYOFRAME_SUPPORTED_SOLVERS is accepted by Model."""
        for solver in PYOFRAME_SUPPORTED_SOLVERS:
            m = Model("west", "linear", solver_name=solver, backend="pyoframe")
            self.assertEqual(m.solver_name, solver)
            self.assertEqual(m.backend, "pyoframe")

    def test_invalid_backend_raises(self):
        """An unsupported modeling backend raises AssertionError."""
        with self.assertRaises(AssertionError):
            Model("west", "linear", backend="invalid_framework")

    def test_pyomo_solver_rejected_for_pyoframe(self):
        """Pyomo-specific solver names raise AssertionError when backend='pyoframe'."""
        with self.assertRaises(AssertionError):
            Model("west", "linear", solver_name="appsi_highs", backend="pyoframe")

    def test_pyoframe_solver_rejected_for_pyomo(self):
        """Pyoframe-specific solver names raise AssertionError when backend='pyomo'."""
        with self.assertRaises(AssertionError):
            Model("west", "linear", solver_name="highs", backend="pyomo")

    def test_supported_constants_exported(self):
        """Backend and Pyoframe solver constants include expected entries."""
        self.assertIn("pyomo", SUPPORTED_BACKENDS)
        self.assertIn("pyoframe", SUPPORTED_BACKENDS)
        self.assertIn("highs", PYOFRAME_SUPPORTED_SOLVERS)
        self.assertIn("gurobi", PYOFRAME_SUPPORTED_SOLVERS)

    def test_resolve_warmstart_pyoframe_highs(self):
        """_resolve_warmstart configures HiGHS options properly for Pyoframe."""
        m = Model("west", "linear", backend="pyoframe", solver_name="highs")

        # Cold start defaults to IPM + crossover
        sname, sparams = m._resolve_warmstart(False)
        self.assertEqual(sname, "highs")
        self.assertEqual(sparams["solver"], "ipm")
        self.assertEqual(sparams["run_crossover"], "on")

        # Warm start forces simplex + crossover off
        sname_ws, sparams_ws = m._resolve_warmstart(True)
        self.assertEqual(sname_ws, "highs")
        self.assertEqual(sparams_ws["solver"], "simplex")
        self.assertEqual(sparams_ws["run_crossover"], "off")

        # Explicit simplex under cold start still disables crossover
        m_simp = Model(
            "west", "linear", backend="pyoframe", solver_name="highs",
            solver_params={"solver": "simplex"},
        )
        _, sparams_simp = m_simp._resolve_warmstart(False)
        self.assertEqual(sparams_simp["run_crossover"], "off")

    def test_resolve_warmstart_pyoframe_gurobi(self):
        """_resolve_warmstart configures Gurobi LPWarmStart and PreDual for Pyoframe."""
        m = Model("west", "linear", backend="pyoframe", solver_name="gurobi")

        sname, sparams = m._resolve_warmstart(False)
        self.assertEqual(sname, "gurobi")
        self.assertEqual(sparams["LPWarmStart"], 0)
        self.assertEqual(sparams["PreDual"], 1)

        _, sparams_ws = m._resolve_warmstart(True)
        self.assertEqual(sparams_ws["LPWarmStart"], 1)

        m_ws2 = Model(
            "west", "linear", backend="pyoframe", solver_name="gurobi",
            solver_params={"LPWarmStart": 2},
        )
        _, sparams_ws2 = m_ws2._resolve_warmstart(True)
        self.assertEqual(sparams_ws2["LPWarmStart"], 2)

        m_ws0 = Model(
            "west", "linear", backend="pyoframe", solver_name="gurobi",
            solver_params={"LPWarmStart": 0},
        )
        _, sparams_ws0 = m_ws0._resolve_warmstart(True)
        self.assertEqual(sparams_ws0["LPWarmStart"], 1)

    def test_missing_pyoframe_raises_helpful_import_error(self):
        """Missing pyoframe raises ImportError directly without triggering retry."""
        from unittest import mock

        m = Model("west", "linear", backend="pyoframe", solver_name="highs")
        with mock.patch(
            "gridops.west.linear_pyoframe._import_pyoframe",
            side_effect=ImportError("pip install \"gridops[pyoframe]\""),
        ):
            with self.assertRaises(ImportError) as ctx:
                m.run(config_file="nonexistent.yml", n_days=1, allow_retry=True)
            self.assertIn("gridops[pyoframe]", str(ctx.exception))


# ===========================================================================
# Tests requiring optional pyoframe[highs] dependency
# ===========================================================================

@unittest.skipUnless(_HAS_PYOFRAME, "pyoframe optional dependency not installed")
class TestBuildAndSolvePyoframeMinimal(unittest.TestCase):
    """Unit tests mirroring TestBuildWestLinearMulti / TestSolveWestLinearMulti."""

    def setUp(self):
        from gridops.west.linear_pyoframe import build_west_linear_pyoframe

        self.build_fn = build_west_linear_pyoframe
        self.data = _make_minimal_data(horizon_hours=2)
        self.silent_opts = {"log_to_console": False, "output_flag": False}

    def test_build_returns_wrapper_with_positive_dims(self):
        """build_west_linear_pyoframe returns a wrapper with positive LP dimensions."""
        wrapper = self.build_fn(self.data, horizon_hours=2, solver_params=self.silent_opts)
        self.assertGreater(wrapper.n_vars, 0)
        self.assertGreater(wrapper.n_constrs, 0)
        self.assertEqual(wrapper.horizon_hours, 2)
        self.assertEqual(wrapper.solver_name, "highs")

    def test_merit_order_demand_balance_and_positive_lmp(self):
        """Minimal 1-bus solve respects merit order, meets demand, and yields positive LMPs."""
        wrapper = self.build_fn(self.data, horizon_hours=2, solver_params=self.silent_opts)
        wrapper.set_manual_inputs(
            demand={("bus_100011", 1): 50.0, ("bus_100011", 2): 50.0},
            fuel_prices={"coal_1": 3.0, "gas_1": 3.0},
        )
        status = wrapper.solve()
        self.assertTrue(wrapper.is_optimal(status))

        sol = wrapper.extract_solution()
        coal_idx = wrapper.static.th_to_idx["coal_1"]
        gas_idx = wrapper.static.th_to_idx["gas_1"]

        # Gas (7.5*3+3 = 25.5 $/MWh) dispatched before Coal (10.5*3+2 = 33.5 $/MWh)
        self.assertAlmostEqual(sol["mwh_th"][0, gas_idx], 50.0, places=4)
        self.assertAlmostEqual(sol["mwh_th"][0, coal_idx], 0.0, places=4)
        self.assertAlmostEqual(sol["slack"][0, 0], 0.0, places=6)
        self.assertAlmostEqual(sol["duals"][0, 0], 25.5, places=4)
        self.assertTrue(np.all(sol["mwh_th"] >= -1e-6))

    def test_persistent_in_place_update_and_re_solve(self):
        """Persistent PyoframeWestModel updates demand in place and re-solves cleanly."""
        wrapper = self.build_fn(
            self.data,
            horizon_hours=2,
            solver_params={**self.silent_opts, "solver": "simplex", "run_crossover": "off"},
            persistent=True,
        )
        # First solve: demand 50 MW -> gas marginal (25.5 $/MWh)
        wrapper.set_manual_inputs(
            demand={("bus_100011", 1): 50.0, ("bus_100011", 2): 50.0},
            fuel_prices={"coal_1": 3.0, "gas_1": 3.0},
        )
        self.assertTrue(wrapper.is_optimal(wrapper.solve()))
        sol1 = wrapper.extract_solution()
        self.assertAlmostEqual(sol1["duals"][0, 0], 25.5, places=4)

        # Second solve in place: demand 250 MW -> gas maxed at 200 MW, coal marginal (33.5 $/MWh)
        wrapper.set_manual_inputs(
            demand={("bus_100011", 1): 250.0, ("bus_100011", 2): 250.0},
            fuel_prices={"coal_1": 3.0, "gas_1": 3.0},
        )
        self.assertTrue(wrapper.is_optimal(wrapper.solve()))
        sol2 = wrapper.extract_solution()
        coal_idx = wrapper.static.th_to_idx["coal_1"]
        gas_idx = wrapper.static.th_to_idx["gas_1"]
        self.assertAlmostEqual(sol2["mwh_th"][0, gas_idx], 200.0, places=4)
        self.assertAlmostEqual(sol2["mwh_th"][0, coal_idx], 50.0, places=4)
        self.assertAlmostEqual(sol2["duals"][0, 0], 33.5, places=4)

    def test_horizon_hours_one_edge_case(self):
        """Model builds and solves cleanly when horizon_hours=1 (no inter-hour constraints)."""
        wrapper = self.build_fn(self.data, horizon_hours=1, solver_params=self.silent_opts)
        wrapper.set_manual_inputs(
            demand={("bus_100011", 1): 80.0},
            fuel_prices={"coal_1": 3.0, "gas_1": 3.0},
        )
        self.assertTrue(wrapper.is_optimal(wrapper.solve()))
        sol = wrapper.extract_solution()
        self.assertAlmostEqual(sol["mwh_th"].sum(), 80.0, places=4)


@unittest.skipUnless(_HAS_PYOFRAME, "pyoframe optional dependency not installed")
class TestPyoframeParityAndWorkflow(unittest.TestCase):
    """End-to-end parity, warmstart, and restart tests against the Pyomo backend."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.silent_opts = {"log_to_console": False, "output_flag": False, "threads": 1}

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_full_parity_vs_pyomo_cold_and_warmstart(self):
        """Pyoframe matches Pyomo on objective, duals, dispatch, flow, slack, and storage."""
        pyomo_dir = self.tmpdir / "pyomo"
        pf_cold_dir = self.tmpdir / "pf_cold"
        pf_warm_dir = self.tmpdir / "pf_warm"

        cfg_pyomo = _write_synthetic_dataset(pyomo_dir, n_days=2)
        cfg_pf_cold = _write_synthetic_dataset(pf_cold_dir, n_days=2)
        cfg_pf_warm = _write_synthetic_dataset(pf_warm_dir, n_days=2)

        m_pyomo = Model(
            "west", "linear", backend="pyomo", solver_name="appsi_highs",
            solver_params=self.silent_opts, warmstart=False,
        )
        m_pyomo.run(config_file=cfg_pyomo, n_days=2, horizon_hours=24, allow_retry=False, fresh_start=True)

        m_pf_cold = Model(
            "west", "linear", backend="pyoframe", solver_name="highs",
            solver_params=self.silent_opts, warmstart=False,
        )
        m_pf_cold.run(config_file=cfg_pf_cold, n_days=2, horizon_hours=24, allow_retry=False, fresh_start=True)

        m_pf_warm = Model(
            "west", "linear", backend="pyoframe", solver_name="highs",
            solver_params=self.silent_opts, warmstart=True,
        )
        m_pf_warm.run(config_file=cfg_pf_warm, n_days=2, horizon_hours=24, allow_retry=False, fresh_start=True)

        cost_pyomo = _compute_total_cost(pyomo_dir / "outputs", cfg_pyomo)

        for label, pf_dir, cfg_pf in [
            ("cold", pf_cold_dir, cfg_pf_cold),
            ("warmstart", pf_warm_dir, cfg_pf_warm),
        ]:
            cost_pf = _compute_total_cost(pf_dir / "outputs", cfg_pf)
            self.assertAlmostEqual(
                cost_pf, cost_pyomo, delta=1e-4,
                msg=f"Objective cost mismatch ({label}): {cost_pf} vs {cost_pyomo}",
            )

            # Check all 8 Parquet outputs for schema, row count, and numerical parity
            for fname, key_cols in [
                ("mwh.parquet", ["Generator", "Type", "Time"]),
                ("flow.parquet", ["Line", "Time"]),
                ("slack.parquet", ["Node", "Time"]),
                ("vlt_angle.parquet", ["Node", "Time"]),
                ("duals.parquet", ["Node", "Time"]),
                ("storage_soc.parquet", ["Storage", "Time"]),
                ("storage_charge.parquet", ["Storage", "Time"]),
                ("storage_discharge.parquet", ["Storage", "Time"]),
            ]:
                df_ref = pd.read_parquet(pyomo_dir / "outputs" / fname)
                df_pf = pd.read_parquet(pf_dir / "outputs" / fname)
                self.assertEqual(list(df_ref.columns), list(df_pf.columns), msg=fname)
                self.assertEqual(df_ref.shape, df_pf.shape, msg=fname)

                merged = df_ref.merge(df_pf, on=key_cols, suffixes=("_ref", "_pf"))
                self.assertEqual(len(merged), len(df_ref), msg=fname)

                if fname == "duals.parquet":
                    # All LMPs should be strictly non-negative and match Pyomo directly
                    self.assertTrue((df_pf["Value"] >= -1e-6).all())
                    max_diff = np.abs(merged["Value_ref"] - merged["Value_pf"]).max()
                    self.assertLess(max_diff, 1e-4, msg=f"duals mismatch ({label}): {max_diff}")
                elif fname == "mwh.parquet":
                    # Nuclear must-run rows must be present with exact values
                    nuc_ref = df_ref[df_ref["Type"] == "Nuclear"].reset_index(drop=True)
                    nuc_pf = df_pf[df_pf["Type"] == "Nuclear"].reset_index(drop=True)
                    self.assertEqual(len(nuc_pf), 48)
                    self.assertEqual(nuc_pf["Generator"].iloc[0], "bus_100011_NUCLEAR")
                    np.testing.assert_allclose(nuc_pf["Value"], nuc_ref["Value"], atol=1e-6)
                    # Total generation by fuel type matches tightly
                    by_type_ref = df_ref.groupby("Type")["Value"].sum()
                    by_type_pf = df_pf.groupby("Type")["Value"].sum()
                    np.testing.assert_allclose(by_type_pf, by_type_ref, atol=1e-3)
                elif fname == "slack.parquet":
                    max_diff = np.abs(merged["Value_ref"] - merged["Value_pf"]).max()
                    self.assertLess(max_diff, 1e-5, msg=f"slack mismatch ({label}): {max_diff}")
                elif fname == "flow.parquet":
                    # Total flow matches (individual hours can trade off on degenerate hydro faces)
                    self.assertAlmostEqual(
                        df_pf["Value"].sum(), df_ref["Value"].sum(), delta=1e-3,
                        msg=f"total flow mismatch ({label})",
                    )
                    # Verify DC power-flow law directly on Pyoframe outputs: Flow * X == 100 * (Theta_from - Theta_to)
                    ang = pd.read_parquet(pf_dir / "outputs" / "vlt_angle.parquet").pivot(
                        index="Time", columns="Node", values="Value"
                    )
                    flw = df_pf.pivot(index="Time", columns="Line", values="Value")
                    np.testing.assert_allclose(
                        flw["line_12"] * 0.05, 100.0 * (ang["bus_100011"] - ang["bus_2"]), atol=1e-4
                    )
                    np.testing.assert_allclose(
                        flw["line_23"] * 0.08, 100.0 * (ang["bus_2"] - ang["bus_3"]), atol=1e-4
                    )
                elif fname in ("storage_charge.parquet", "storage_discharge.parquet"):
                    self.assertAlmostEqual(
                        df_pf["Value"].sum(), df_ref["Value"].sum(), delta=1e-3,
                        msg=f"{fname} total mismatch ({label})",
                    )
                elif fname == "storage_soc.parquet":
                    # SoC must stay within physical [min_SoC, max_SoC] bounds
                    for st_name, lo, hi in [("bat_3a", 10.0, 100.0), ("bat_3b", 5.0, 60.0)]:
                        vals = df_pf.loc[df_pf["Storage"] == st_name, "Value"]
                        self.assertTrue((vals >= lo - 1e-6).all())
                        self.assertTrue((vals <= hi + 1e-6).all())
                elif fname == "vlt_angle.parquet":
                    # Reference bus angle must be identically 0 in every hour
                    ref_angles = df_pf.loc[df_pf["Node"] == "bus_100011", "Value"]
                    np.testing.assert_allclose(ref_angles, 0.0, atol=1e-8)

            # Verify solver_parameters.json audit file was written
            sp_file = pf_dir / "restart" / "solver_parameters.json"
            self.assertTrue(sp_file.is_file())
            loaded_sp = load_solver_parameters(str(sp_file))
            self.assertEqual(set(loaded_sp.keys()), {0, 1})

    def test_restart_save_and_resume_matches_uninterrupted_run(self):
        """Stopping after day 1 with a restart file and resuming day 2 matches a full 2-day run."""
        from gridops.west.linear_pyoframe import west_linear_pyoframe

        full_dir = self.tmpdir / "full"
        split_dir = self.tmpdir / "split"
        cfg_full = _write_synthetic_dataset(full_dir, n_days=2)
        cfg_split = _write_synthetic_dataset(split_dir, n_days=2)

        # Full uninterrupted 2-day run
        m_full = Model(
            "west", "linear", backend="pyoframe", solver_name="highs",
            solver_params=self.silent_opts,
        )
        m_full.run(config_file=cfg_full, n_days=2, horizon_hours=24, allow_retry=False, fresh_start=True)

        # Split run: horizon 0 only with break_run=True and restart_write_frequency=1
        last_day = west_linear_pyoframe(
            config_file=cfg_split,
            solver_name="highs",
            solver_params={**self.silent_opts, "solver": "ipm", "run_crossover": "on"},
            warmstart=False,
            n_days=2,
            horizon_hours=24,
            save_restart_file=True,
            break_run=True,
            restart_write_frequency=1,
            fresh_start=True,
            clear_restart=False,
        )
        self.assertEqual(last_day, 1)
        rst_file = get_restart_file(str(split_dir / "restart"))
        self.assertIsNotNone(rst_file)
        self.assertIn("day001", rst_file)

        # Resume day 2 through Model.run (picks up day001 restart file)
        m_resume = Model(
            "west", "linear", backend="pyoframe", solver_name="highs",
            solver_params=self.silent_opts,
        )
        m_resume.run(
            config_file=cfg_split,
            n_days=2,
            horizon_hours=24,
            allow_retry=False,
            fresh_start=False,
            clear_restart=True,
        )
        # Restart files should be cleaned up on successful completion
        self.assertIsNone(get_restart_file(str(split_dir / "restart")))

        # Compare outputs against uninterrupted run
        cost_full = _compute_total_cost(full_dir / "outputs", cfg_full)
        cost_split = _compute_total_cost(split_dir / "outputs", cfg_split)
        self.assertAlmostEqual(cost_split, cost_full, delta=1e-4)

        duals_full = pd.read_parquet(full_dir / "outputs" / "duals.parquet")
        duals_split = pd.read_parquet(split_dir / "outputs" / "duals.parquet")
        np.testing.assert_allclose(duals_split["Value"], duals_full["Value"], atol=1e-5)

    def test_cross_backend_restart_file_raises_clear_error(self):
        """Loading a Pyoframe restart file with Pyomo (or vice versa) raises ValueError."""
        from gridops.west.linear_pyoframe import west_linear_pyoframe

        run_dir = self.tmpdir / "cross"
        cfg_path = _write_synthetic_dataset(run_dir, n_days=2)

        west_linear_pyoframe(
            config_file=cfg_path,
            solver_name="highs",
            solver_params={**self.silent_opts, "solver": "ipm", "run_crossover": "on"},
            n_days=2,
            horizon_hours=24,
            save_restart_file=True,
            break_run=True,
            restart_write_frequency=1,
            fresh_start=True,
            clear_restart=False,
        )
        # Attempting to resume this Pyoframe restart file with Pyomo should fail clearly
        with self.assertRaises(ValueError):
            go.west.launch.west_linear(
                config_file=cfg_path,
                solver_name="appsi_highs",
                solver_params=self.silent_opts,
                n_days=2,
                horizon_hours=24,
                fresh_start=False,
            )


if __name__ == "__main__":
    unittest.main()
