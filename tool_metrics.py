"""Capture tool requests at their local execution boundaries during an eval."""

from contextlib import contextmanager
from contextvars import ContextVar

METRICS_PREFIX = "eval_tool_calls "
_current_calls = ContextVar("eval_tool_calls", default=None)


@contextmanager
def capture_tool_calls():
    calls = []
    token = _current_calls.set(calls)
    try:
        yield calls
    finally:
        _current_calls.reset(token)


def record_tool_call(name):
    calls = _current_calls.get()
    if calls is not None:
        calls.append(name)
