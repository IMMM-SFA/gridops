Solvers and backends
====================

gridops supports two optimization modeling backends selected via the ``backend``
argument of :class:`~gridops.model.Model`:

* **Pyomo** (``backend="pyomo"``, default): builds a Pyomo ``ConcreteModel`` and
  passes it to a solver through :class:`~gridops.solvers.GoSolver`, a thin wrapper
  around Pyomo's ``SolverFactory``.
* **Pyoframe** (``backend="pyoframe"``, optional): builds the exact same linear
  program using `Pyoframe <https://pyoframe.com/>`_ (Polars DataFrame algebra backed
  by `PyOptInterface <https://metab0t.github.io/PyOptInterface/>`_). Install with
  ``pip install "gridops[pyoframe]"``.

Supported solvers
-----------------

.. list-table::
   :header-rows: 1
   :widths: 14 22 14 50

   * - Backend (``backend=``)
     - Solver name (``solver_name=``)
     - License
     - Notes
   * - ``"pyomo"`` (default)
     - ``"appsi_highs"`` (default)
     - Open source
     - HiGHS through Pyomo's persistent APPSI interface. Installed with gridops via
       ``highspy``.
   * - ``"pyomo"``
     - ``"appsi_gurobi"``
     - Commercial
     - Gurobi through the persistent APPSI interface (``gurobipy``). Supports warm
       starts.
   * - ``"pyomo"``
     - ``"gurobi"``
     - Commercial
     - Gurobi through Pyomo's standard interface. Does not support warm starts.
   * - ``"pyoframe"``
     - ``"highs"`` (default)
     - Open source
     - HiGHS through PyOptInterface (``highsbox``). Installed with
       ``gridops[pyoframe]``.
   * - ``"pyoframe"``
     - ``"gurobi"``
     - Commercial
     - Gurobi through PyOptInterface. Supports warm starts.
   * - ``"pyoframe"``
     - ``"copt"``, ``"mosek"``, ``"ipopt"``
     - Commercial / OSS
     - Additional solvers supported by Pyoframe/PyOptInterface when their solver
       libraries are installed.

If ``solver_name`` is omitted (``None``), gridops defaults to ``"appsi_highs"`` for
``backend="pyomo"`` and ``"highs"`` for ``backend="pyoframe"``. Any unsupported
backend or solver combination raises an error when :class:`~gridops.model.Model` is
created.

Solver options
--------------

``solver_params`` is a dictionary of options passed to the solver unchanged. gridops
doesn't add defaults of its own, apart from the warm start policy below. Option names
are solver-specific: see the
`HiGHS options <https://ergo-code.github.io/HiGHS/stable/options/definitions/>`_ and the
`Gurobi parameters <https://docs.gurobi.com/projects/optimizer/en/current/reference/parameters.html>`_.

.. tab-set::

   .. tab-item:: Pyomo (default)

      .. code-block:: python

         import gridops as go

         model = go.Model(
             region="west",
             problem="linear",
             solver_name="appsi_highs",
             solver_params={
                 "presolve": "on",
                 "solver": "ipm",
                 "time_limit": 3600,
                 "threads": 8,
                 "log_to_console": False,
             },
         )

   .. tab-item:: Pyoframe

      .. code-block:: python

         import gridops as go

         model = go.Model(
             region="west",
             problem="linear",
             backend="pyoframe",
             solver_name="highs",
             solver_params={
                 "presolve": "on",
                 "solver": "ipm",
                 "time_limit": 3600,
                 "threads": 0,
                 "log_to_console": False,
                 "output_flag": False,
             },
         )

Warm starts
-----------

Consecutive horizons often have similar solutions. With warm starts enabled, the
solver begins each horizon from the previous horizon's basis. Set ``warmstart`` when
creating the model, or override it for one run with
``Model.run(..., warmstart=...)``. Depending on the backend, solver, and setting,
gridops adjusts ``solver_params`` as follows:

.. list-table::
   :header-rows: 1
   :widths: 14 16 14 56

   * - Backend
     - Solver
     - ``warmstart=``
     - Effective settings
   * - ``pyomo``
     - ``appsi_highs``
     - ``False`` (default)
     - ``solver="ipm"`` and ``run_crossover="on"`` unless you set them. The HiGHS
       state is cleared before every horizon after the first.
   * - ``pyomo``
     - ``appsi_highs``
     - ``True``
     - ``solver="simplex"`` and ``run_crossover="off"``, so the persistent
       interface reuses the previous basis.
   * - ``pyomo``
     - ``appsi_gurobi``
     - ``False``
     - ``LPWarmStart=0``. ``PreDual=1`` unless you set it.
   * - ``pyomo``
     - ``appsi_gurobi``
     - ``True``
     - ``LPWarmStart=1``, or keeps ``LPWarmStart=2`` if you set it. A user value of
       ``0`` is overridden with a warning.
   * - ``pyomo``
     - ``gurobi``
     - ``False``
     - ``PreDual=1`` unless you set it.
   * - ``pyomo``
     - ``gurobi``
     - ``True``
     - Switches to ``appsi_gurobi`` with ``LPWarmStart=1`` (or keeps ``2``) and logs
       a warning.
   * - ``pyoframe``
     - ``highs``
     - ``False`` (default)
     - ``solver="ipm"`` and ``run_crossover="on"`` unless you set them. A fresh
       lightweight model is built per horizon for a clean solver state.
   * - ``pyoframe``
     - ``highs``
     - ``True``
     - ``solver="simplex"`` and ``run_crossover="off"``. One persistent model is
       updated in place via PyOptInterface to reuse the previous basis.
   * - ``pyoframe``
     - ``gurobi``
     - ``False``
     - ``LPWarmStart=0``. ``PreDual=1`` unless you set it. Fresh model per horizon.
   * - ``pyoframe``
     - ``gurobi``
     - ``True``
     - ``LPWarmStart=1`` (or keeps ``2``; overrides ``0`` with a warning). One
       persistent model is updated in place to reuse the previous basis.

With HiGHS on either backend, choosing ``solver="simplex"`` always turns crossover off.

Pyomo vs. Pyoframe benchmark
----------------------------

The table below compares serial end-to-end execution of ``backend="pyomo"`` and
``backend="pyoframe"`` on the bundled 48-hour (two 24-hour rolling horizons) U.S.
Western Interconnection example dataset (125 buses, 786 transmission lines, 1,696
generators, and 64 storage units) with ``warmstart=False``. Each run was executed
in an isolated subprocess using ``benchmarks/benchmark_pyoframe.py`` on macOS arm64
(16-core Apple Silicon, Python 3.13.3, Pyomo 6.10.1 / ``highspy`` 1.15.1, Pyoframe
1.9.1 / ``pyoptinterface`` 0.6.1 / ``highsbox`` 1.13.1).

.. list-table::
   :header-rows: 1
   :widths: 11 13 8 8 10 10 9 9 9 10 11 10

   * - Backend
     - Solver
     - Algo
     - Threads
     - Vars
     - Constrs
     - Build (s)
     - Update (s)
     - Solve (s)
     - Total (s)
     - Peak RSS (MiB)
     - Obj Rel Diff
   * - ``pyomo``
     - ``appsi_highs``
     - ``ipm``
     - 1
     - 89,040
     - 178,478
     - 1.02
     - 1.52
     - 75.52
     - 78.35
     - 1,057.2
     - 3.74e-15
   * - ``pyomo``
     - ``appsi_highs``
     - ``ipm``
     - auto
     - 89,040
     - 178,478
     - 1.03
     - 1.52
     - 75.47
     - 78.30
     - 1,110.2
     - 3.74e-15
   * - ``pyomo``
     - ``appsi_highs``
     - ``ipx``
     - 1
     - 89,040
     - 178,478
     - 1.03
     - 1.51
     - 76.06
     - 78.88
     - 1,100.6
     - 3.74e-15
   * - ``pyoframe``
     - ``highs``
     - ``ipm``
     - 1
     - 89,041
     - 135,030
     - 1.13
     - 0.01
     - 31.29
     - **32.74**
     - 969.8
     - 1.42e-13
   * - ``pyoframe``
     - ``highs``
     - ``ipm``
     - auto
     - 89,041
     - 135,030
     - 1.13
     - 0.01
     - 20.46
     - **21.94**
     - 992.2
     - 1.42e-13
   * - ``pyoframe``
     - ``highs``
     - ``ipx``
     - 1
     - 89,041
     - 135,030
     - 1.15
     - 0.01
     - 78.39
     - 79.87
     - 963.6
     - 2.10e-06

Key takeaways:

* **2.4x–3.6x faster end-to-end under default settings:** With the default
  ``solver="ipm"``, Pyoframe completes the 48-hour run in **32.7 s** on 1 thread
  (2.39x faster than Pyomo) and **21.9 s** with ``threads=0`` (3.57x faster). Under
  ``solver="ipx"`` (single-threaded), both backends spend ~76–78 s inside HiGHS,
  showing that the LP solve dominates total runtime and that ``highsbox`` 1.13.1's
  ``ipm`` dispatch (HiPO) accounts for the largest share of the solve speedup,
  scaling cleanly across threads.
* **24% fewer LP rows and lower memory:** Enforcing generator capacities, hydro
  min/max limits, renewable profiles, and hour-1 ramp/storage caps as variable column
  bounds reduces constraint count from 178,478 to 135,030 and lowers peak RSS by
  ~90–120 MiB (~8–11%).
* **150x faster per-horizon parameter updates:** Vectorized NumPy horizon slicing
  reduces per-horizon parameter preparation from ~0.76 s/horizon in Pyomo to
  ~0.003 s/horizon in Pyoframe.
* **Numerical parity and LMP sign consistency:** Daily objective values match the
  bundled v1.1.0 reference outputs to ``1.85e-14`` (Day 1) and ``1.42e-13`` (Day 2),
  total generation by fuel type matches to ``1.6e-7`` MWh, and LMP magnitudes match
  to ``2.6e-8`` $/MWh. Because Pyoframe keeps all bus-balance decision variables on
  the left-hand side, reported LMP duals are uniformly non-negative (``+$/MWh``)
  across all buses.
