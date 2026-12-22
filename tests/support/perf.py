"""Timing assertions that stay honest under a coverage tracer.

Wall-clock budgets are product requirements (and asserted as such), but per-iteration speed
measured *inside* an instrumented interpreter is not: `pytest --cov` can make pure-Python search
loops several times slower. Tests use these helpers for throughput expectations only."""
import sys


def tracing():
    """True when a coverage/profiling tracer is active in this interpreter."""
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        return any(monitoring.get_tool(tool) is not None for tool in range(6))
    return False


def min_iterations(normal):
    """The throughput a search should reach normally; under a tracer just "made progress"."""
    return 1 if tracing() else normal
