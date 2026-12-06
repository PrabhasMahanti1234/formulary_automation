"""A wall-clock budget for a run, and the arithmetic for spending it.

The problem this solves
-----------------------
A run used to have many small timeouts and no big one. Each individual wait
was defensible -- 45s per HTTP fetch, 30s per navigation, 6s for
``networkidle``, three retries here, five start URLs there -- and multiplied
together they exceeded any sane wall clock. The observable result was that
runs did not *fail*, they were *killed*, and a killed run writes nothing at
all: 80 already-discovered formulary URLs die with the process.

A deadline inverts that. The run is given one budget up front. Every blocking
operation asks the deadline how long it may take rather than naming its own
timeout, so no single step can consume the whole run, and when the budget is
gone the run *lands* -- writing whatever it found -- instead of being shot.

Design notes
------------
* ``remaining`` is the only real state; everything else is arithmetic on it.
* A deadline with no budget (``None``) is infinite, so every call site can be
  written the same way whether or not the operator set a limit.
* ``reserve`` is budget the run refuses to spend on discovery, held back for
  extraction and writing the outputs. Finding a URL and then dying before the
  CSV is written is the one outcome worse than finding nothing.
* Nothing here raises on its own. Callers ask ``expired`` or call ``check()``
  explicitly, because unwinding a browser session through an exception thrown
  from arbitrary depth is how you leak Chromium processes.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, List, Optional

__all__ = ["Deadline", "DeadlineExceeded", "Phase"]

INF = float("inf")


class DeadlineExceeded(RuntimeError):
    """Raised only by :meth:`Deadline.check`, never spontaneously."""


@dataclass
class Phase:
    """One named span of work, for the end-of-run time report."""
    name: str
    seconds: float
    note: str = ""


class Deadline:
    """Wall-clock budget for a run or a sub-part of one.

    >>> d = Deadline(60, reserve=10)
    >>> d.spendable <= 50
    True
    """

    def __init__(self, budget: Optional[float] = None, reserve: float = 0.0,
                 name: str = "run", started: Optional[float] = None):
        self.budget = None if budget is None else max(0.0, float(budget))
        self.reserve = max(0.0, float(reserve))
        self.name = name
        self.started = started if started is not None else time.monotonic()
        self.phases: List[Phase] = []
        self._reserve_released = False

    # -- state --------------------------------------------------------------
    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def remaining(self) -> float:
        """Seconds left before the hard budget, ignoring the reserve."""
        if self.budget is None:
            return INF
        return max(0.0, self.budget - self.elapsed)

    @property
    def spendable(self) -> float:
        """Seconds a discovery step may still use, keeping the reserve intact."""
        if self.budget is None:
            return INF
        held = 0.0 if self._reserve_released else self.reserve
        return max(0.0, self.remaining - held)

    @property
    def expired(self) -> bool:
        """True once discovery must stop (the reserve may still be available)."""
        return self.spendable <= 0.0

    @property
    def dead(self) -> bool:
        """True once even the reserve is gone."""
        return self.remaining <= 0.0

    @property
    def infinite(self) -> bool:
        return self.budget is None

    def release_reserve(self) -> None:
        """Stop holding the reserve back -- called when discovery is over."""
        self._reserve_released = True

    def check(self, what: str = "") -> None:
        if self.expired:
            raise DeadlineExceeded(
                f"{self.name} budget of {self.budget:.0f}s exhausted"
                + (f" during {what}" if what else ""))

    # -- handing budget to a blocking call ----------------------------------
    def seconds(self, want: float, floor: float = 1.0,
                fraction: float = 1.0) -> float:
        """The timeout a single blocking call should actually use.

        ``want`` is what the call would like; the result is never more than
        ``fraction`` of what is left, and never below ``floor`` (a timeout of
        0.2s just converts a slow success into a guaranteed failure).
        """
        if self.infinite:
            return float(want)
        allowance = self.spendable * max(0.0, min(1.0, fraction))
        return max(float(floor), min(float(want), allowance))

    def ms(self, want_ms: float, floor_ms: float = 1000.0,
           fraction: float = 1.0) -> int:
        """Same as :meth:`seconds` but in milliseconds, for Playwright."""
        return int(self.seconds(want_ms / 1000.0, floor_ms / 1000.0, fraction) * 1000)

    def child(self, fraction: float = 0.5, name: str = "", reserve: float = 0.0
              ) -> "Deadline":
        """A sub-budget worth ``fraction`` of what is currently spendable.

        Used to stop one stage (say, the browser agent) from eating the budget
        that the next stage (extraction) still needs.
        """
        if self.infinite:
            return Deadline(None, reserve=reserve, name=name or self.name)
        return Deadline(self.spendable * max(0.0, min(1.0, fraction)),
                        reserve=reserve, name=name or self.name)

    def slice_for(self, count: int, floor: float = 2.0) -> float:
        """Per-item budget when ``count`` items must share what is left."""
        if self.infinite:
            return INF
        return max(floor, self.spendable / max(1, count))

    # -- reporting ----------------------------------------------------------
    @contextmanager
    def phase(self, name: str) -> Iterator["Deadline"]:
        """Time a named span and record it for the summary."""
        start = time.monotonic()
        try:
            yield self
        finally:
            self.phases.append(Phase(name, time.monotonic() - start))

    def report(self) -> List[str]:
        lines = []
        for ph in self.phases:
            lines.append(f"{ph.name:<34} {ph.seconds:7.1f}s"
                         + (f"  {ph.note}" if ph.note else ""))
        total = f"{self.elapsed:.1f}s"
        if self.budget is not None:
            total += f" of {self.budget:.0f}s budget"
        lines.append(f"{'total':<34} {total:>8}")
        return lines

    def __repr__(self) -> str:  # pragma: no cover - display only
        if self.infinite:
            return f"<Deadline {self.name} unlimited, {self.elapsed:.1f}s elapsed>"
        return (f"<Deadline {self.name} {self.remaining:.1f}s left "
                f"of {self.budget:.0f}s>")
