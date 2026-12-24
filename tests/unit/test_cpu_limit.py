"""cpu_limit: library code with no limits of its own is stopped once it has used its processor time,
wherever it is, and nothing is left behind for the code that runs afterwards."""
import sys
import threading
import time
from datetime import datetime

import pytest
from dateutil.rrule import rrulestr

import cpu_limit


def spin():
    while True:
        pass


def looks_for_30_february():
    start = datetime(2026, 1, 1)
    rrulestr("FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=30", dtstart=start).between(start, datetime(2027, 1, 1))


def swallows_errors():
    while True:
        try:
            looks_for_30_february()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def nothing_left_behind():
    yield
    assert sys.monitoring.get_events(cpu_limit._TOOL) == 0 and not cpu_limit._ends


@pytest.mark.parametrize("work", [spin, looks_for_30_february, swallows_errors,
                                  lambda: [n for n in iter(int, 1) if n], lambda: sum(1 for _ in iter(int, 1))])
def test_endless_work_is_stopped(work):
    with pytest.raises(cpu_limit.TooSlow):
        cpu_limit.run(0.05, work)


def test_ordinary_work_returns_its_value_or_raises_its_own_error():
    assert cpu_limit.run(5, divmod, 17, 5) == (3, 2)
    with pytest.raises(ZeroDivisionError):
        cpu_limit.run(5, divmod, 17, 0)


def test_a_step_is_stopped_only_in_a_thread_that_is_late():
    """What Python calls before every step once the time is up (coverage can't see it at work there)."""
    me = threading.get_ident()
    assert cpu_limit._check() is None                                       # this thread has no limit
    try:
        cpu_limit._ends[me] = time.thread_time() + 60
        assert cpu_limit._check() is None
        cpu_limit._ends[me] = 0
        with pytest.raises(cpu_limit._Stop):
            cpu_limit._check()
    finally:
        cpu_limit._ends.pop(me)


def test_waiting_does_not_count_only_computing_does():
    opened = threading.Event()
    threading.Timer(0.2, opened.set).start()
    assert cpu_limit.run(0.05, opened.wait, 10) is True


def test_only_the_thread_that_is_late_is_stopped():
    late, answers = threading.Event(), []

    def neighbour():                        # computes the whole time that the other one is being stopped
        total = 0
        while not late.is_set():
            total += sum(range(100))
        answers.append(total % sum(range(100)))

    thread = threading.Thread(target=neighbour)
    thread.start()
    try:
        with pytest.raises(cpu_limit.TooSlow):
            cpu_limit.run(0.05, spin)
    finally:
        late.set()
        thread.join(10)
    assert answers == [0]
