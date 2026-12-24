"""A clock for tests of time budgets that is right on a busy machine, too.

The wall clock also counts what other processes do meanwhile. And no clock says how fast a search should be: the processor
of a CI machine and `pytest --cov` make it several times slower. So compare it with other work of the same kind."""
import time
from types import SimpleNamespace


def cpu_clock(monkeypatch, module):
    """Make ``module`` keep its time budget in CPU time of this thread, and return that clock for the
    test's own measurement: a parallel test run or a busy CI machine can't eat the budget."""
    monkeypatch.setattr(module, "_time", SimpleNamespace(perf_counter=time.thread_time))
    return time.thread_time
