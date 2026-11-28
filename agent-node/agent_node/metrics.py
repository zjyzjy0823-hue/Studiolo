from _thread import LockType
from dataclasses import dataclass, field
from math import ceil
from threading import Lock
from typing import Any


_MAX_TIMING_SAMPLES = 200


@dataclass
class MetricsRegistry:
    counters: dict[str, int] = field(default_factory=dict)
    timings: dict[str, list[float]] = field(default_factory=dict)
    _lock: LockType = field(default_factory=Lock, init=False, repr=False, compare=False)

    def inc(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + amount

    def observe(self, name: str, ms: float) -> None:
        sample = float(ms)
        with self._lock:
            samples = self.timings.setdefault(name, [])
            samples.append(sample)
            del samples[:-_MAX_TIMING_SAMPLES]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            timings = {}
            for name, samples in self.timings.items():
                if not samples:
                    continue
                ordered = sorted(samples)
                count = len(ordered)
                timings[name] = {
                    "count": count,
                    "avgMs": sum(ordered) / count,
                    "p95Ms": ordered[ceil(0.95 * count) - 1],
                    "maxMs": ordered[-1],
                }
            return {"counters": self.counters.copy(), "timings": timings}
