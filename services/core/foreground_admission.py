"""One verified personal Core admission controls foreground priority."""
from contextlib import contextmanager
from uuid import uuid4


@contextmanager
def foreground_admission(life, identity, session):
    # Existing authentication is authoritative; never attach a group/other user.
    runtime = getattr(life, "runtime", None)
    if (life is None or runtime is None or not life.allows(identity, session)
            or not callable(getattr(runtime, "enter_foreground", None))
            or not callable(getattr(runtime, "leave_foreground", None))):
        yield
        return
    ticket = "core-turn-" + uuid4().hex
    runtime.enter_foreground(ticket)
    try:
        yield
    finally:
        runtime.leave_foreground(ticket)
