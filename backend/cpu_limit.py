"""A limit on processor time for library code that has none of its own.

A calendar of 178 bytes ("30 February, every hour") or a crafted PDF keeps the library that reads it
busy for minutes. ``run()`` ends such work. An ordinary file costs nothing extra: a timer waits beside
the work, and only when the time is up does Python report every step to ``_check``, which stops the
thread that is late. Such work runs alone: side by side it would take as long, with all of its memory
in use at once.
"""
import sys
import threading
import time

_TOOL = 4                       # one of the numbers sys.monitoring leaves to applications
_CALL, _LOOP = sys.monitoring.events.PY_START, sys.monitoring.events.JUMP
_ends = {}                      # thread -> the reading of its own processor clock at which it has to stop
_lock = threading.Lock()
_alone = threading.Lock()


class TooSlow(Exception):
    """The work needed more processor time than it was given."""


class _Stop(BaseException):     # passes every ``except Exception`` on its way out of the library
    pass


def _check(*_step):
    end = _ends.get(threading.get_ident())
    if end is not None and time.thread_time() > end:
        raise _Stop


sys.monitoring.use_tool_id(_TOOL, "cpu_limit")
sys.monitoring.register_callback(_TOOL, _CALL, _check)
sys.monitoring.register_callback(_TOOL, _LOOP, _check)


def run(seconds, work, *args):
    """``work(*args)``, or TooSlow once it has used ``seconds`` of processor time. For work that only
    computes: it can be stopped between any two steps. Not to be nested."""
    with _alone:
        return _run(seconds, work, args)


def _run(seconds, work, args):
    thread, end = threading.get_ident(), time.thread_time() + seconds

    def time_is_up():
        with _lock:
            if _ends.get(thread) == end:
                sys.monitoring.set_events(_TOOL, _CALL | _LOOP)

    timer = threading.Timer(seconds, time_is_up)
    timer.daemon = True
    _ends[thread] = end
    try:
        timer.start()
        return work(*args)
    except _Stop:
        raise TooSlow from None
    finally:
        _ends.pop(thread, None)         # first: from here on nothing is stopped any more
        timer.cancel()
        with _lock:
            if not _ends:
                sys.monitoring.set_events(_TOOL, 0)
