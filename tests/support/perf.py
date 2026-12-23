"""Timing assertions that stay honest under a coverage tracer and on a busy machine.

Time budgets are product requirements (and asserted as such), but per-iteration speed measured
*inside* an instrumented interpreter is not: `pytest --cov` can make pure-Python search loops
several times slower. And the wall clock also counts what other processes do meanwhile."""
import sys
import time
from types import SimpleNamespace


def tracing():
    """True when a coverage/profiling tracer is active in this interpreter."""
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        return any(monitoring.get_tool(tool) is not None for tool in range(6))
    return False


def cpu_clock(monkeypatch, module):
    """Make ``module`` keep its time budget in CPU time of this thread, and return that clock for the
    test's own measurement: a parallel test run or a busy CI machine can't eat the budget."""
    monkeypatch.setattr(module, "_time", SimpleNamespace(perf_counter=time.thread_time))
    return time.thread_time


def min_iterations(normal):
    """The throughput a search should reach in its time budget. Nothing under a tracer: how much that
    slows the search down depends on the machine, so any number there passes or fails by luck."""
    return 0 if tracing() else normal
