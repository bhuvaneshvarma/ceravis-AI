from __future__ import annotations

import os

_POOLS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
          "GOTO_NUM_THREADS", "NUMEXPR_NUM_THREADS")


def cap_math_threads() -> None:
    for var in _POOLS:
        os.environ.setdefault(var, "1")
    os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
