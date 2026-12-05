from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from itertools import accumulate
from threading import Lock
from time import perf_counter

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
_LIMITS = (*map(str, _BUCKETS), "+Inf")
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT", "TRACE"})
_PROBES = frozenset({"/health", "/ready", "/metrics"})
_COUNTER = "cha_bagan_http_requests_total"
_HISTOGRAM = "cha_bagan_http_response_start_seconds"


@dataclass
class _Duration:
    buckets: list[int] = field(default_factory=lambda: [0] * len(_LIMITS))
    seconds: float = 0.0


class ApiMetrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._requests: Counter[tuple[str, str, int]] = Counter()
        self._durations: dict[tuple[str, str], _Duration] = {}

    def observe(self, method: str, route: str, status: int, elapsed: float) -> None:
        key = (method, route)
        with self._lock:
            self._requests[method, route, status] += 1
            duration = self._durations.get(key)
            if duration is None:
                duration = self._durations[key] = _Duration()
            duration.buckets[bisect_left(_BUCKETS, elapsed)] += 1
            duration.seconds += elapsed

    def render(self) -> str:
        with self._lock:
            requests = sorted(self._requests.items())
            durations = [(key, item.buckets.copy(), item.seconds) for key, item in sorted(self._durations.items())]
        lines = [
            f"# HELP {_COUNTER} API HTTP responses by method, route template and status.",
            f"# TYPE {_COUNTER} counter",
        ]
        for (method, route, status), count in requests:
            lines.append(f'{_COUNTER}{{method="{method}",route="{route}",status="{status}"}} {count}')
        lines += [
            f"# HELP {_HISTOGRAM} Seconds from request arrival to the response headers.",
            f"# TYPE {_HISTOGRAM} histogram",
        ]
        for (method, route), buckets, seconds in durations:
            labels = f'method="{method}",route="{route}"'
            counts = list(accumulate(buckets))
            for limit, count in zip(_LIMITS, counts, strict=True):
                lines.append(f'{_HISTOGRAM}_bucket{{{labels},le="{limit}"}} {count}')
            lines.append(f"{_HISTOGRAM}_count{{{labels}}} {counts[-1]}")
            lines.append(f"{_HISTOGRAM}_sum{{{labels}}} {seconds:.9f}")
        return "\n".join(lines) + "\n"


class ApiMetricsMiddleware:
    def __init__(self, app: ASGIApp, metrics: ApiMetrics):
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _PROBES or scope["path"].startswith("/assets/"):
            await self.app(scope, receive, send)
            return

        started_at = perf_counter()
        observed = False

        def observe(status: int) -> None:
            nonlocal observed
            if observed:
                return
            observed = True
            method = scope["method"]
            # The router sets this to a registered template. Raw paths can contain IDs or credentials.
            route = getattr(scope.get("route"), "path", "unmatched")
            label = route.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            self.metrics.observe(method if method in _METHODS else "OTHER", label, status, perf_counter() - started_at)

        async def send_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                observe(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        except Exception:
            observe(500)
            raise
