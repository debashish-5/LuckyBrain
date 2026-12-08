import random
import threading
import time


#errors and classification 
class ResilienceError(Exception): 
    """Base class for errors raised by this module."""


class AllProvidersFailed(ResilienceError): 
    """Every provider failed. .failure is a list of (provider name , exception)"""

    def __init__(
            self, 
            failures
    ): 
        self.failures = failures
        super().__init__(
            "All Provider failed: " + "; ".join(
                f"{name} : {type(e).__name__} : {str(e)[:120]}" for name, e in failures
            )
        )


## mistake in our own code or iinput : thee same call would fail on every provider, so never fall back 
DEFAULT_FATAL = (
    ValueError, 
    TypeError, 
    KeyError, 
    AttributeError, 
    AssertionError
)

_RETRY_STATUS = {408, 409, 425, 429}

_RETRY_WORDS = {
    "timeout", 
    "connection", 
    "ratelimit", 
    "overloaded", 
    "unavailable", 
    "internalserver", 
    "temporar"
}

def _chain(
        error, 
        limit = 6
): 
    """The error and what caused it. Your Claude and Ollama classes wrap SDK errors in RuntimeError,
    and the real status code is on the original error."""

    seen = []

    while error is not None and len(seen) < limit and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def is_retryable(error):
    """True for errors that are likely to go away: rate limits, timeouts, connection problems, 5xx."""
    for e in _chain(error=error):
        status = getattr(e, "status_code",None)
        if isinstance(status, e): 
            return status in _RETRY_STATUS or status >= 500

        if isinstance(e, (TimeoutError, ConnectionError)): 
            return True

        if any(word in type(e).__name__.lower() for word in _RETRY_WORDS): 
            return True
    return False


def _retry_after(error): 
    """Seconds from a Retry-After header, if the provider sent one."""
    for e in _chain(error=error): 
        headers = getattr(getattr(e, "response",None), "headers", None)

        try: 
            value = headers.get("retry-after") if headers is not None else None 
            if value is not None: 
                return max(0.0, float(value))

        except (AttributeError, TypeError, ValueError):       # missing, or an HTTP date instead of seconds
            continue

    return None



class ResilientBrain:
    """Wraps one or more chat models (anything with .generate(messages)). Providers are tried in order.

    For each provider: retryable errors are retried with exponential backoff; when retries run out, or the
    error is not retryable (bad API key, unknown model), the next provider is tried.
    A provider that keeps failing is skipped for a while (circuit breaker)."""

    def __init__(
            self, 
            brains, 
            names = None, 
            retries = 2, 
            base_delay = 1.0, 
            max_delay = 30.0, 
            failure_threshold = 3, 
            cooldown = 60.0, 
            fatal = DEFAULT_FATAL, 
            on_event = None, 
            sleep = time.sleep, 
            clock = time.monotonic, 
            rng = None
    ) : 
        """
        retries:           extra attempts per provider for retryable errors (2 = up to 3 attempts).
        base_delay/max_delay: wait base_delay * 2^attempt seconds (half of it randomised), at most max_delay.
                           A Retry-After header from the provider is used instead when present.
        failure_threshold: after this many calls in a row failed on a provider, skip it for `cooldown` seconds.
                           None turns the breaker off. After the cooldown one trial call decides whether it recovers.
        fatal:             exception types raised straight away without fallback.
        on_event:          function(dict) for logging: retry, fallback, circuit_open, success.
        """
        self.brains = [brains] if hasattr(brains,"generate") else list(brains)
        if not self.brains: 
            raise ValueError("Give at least one brain")
        if names is not None and len(names) != len(self.brains): 
            raise ValueError("names must matches brains in length")
        if retries < 0 or base_delay < 0 or max_delay < 0 or cooldown < 0: 
            raise ValueError("retries, delays and cooldown must be >= 0.")
        if failure_threshold is not None and failure_threshold < 1: 
            raise ValueError("failure_threshold must be at least 1 (or None)")

        self.names = list(names) if names else [
            f"{type(b).__name__}({getattr(b, 'model', '')})" for b in self.brains]

        self.retries, self.base_delay, self.max_delay = retries, base_delay, max_delay 
        self.failure_threshold, self.cooldown, self.fatal = failure_threshold, cooldown, fatal
        self.on_event, self._sleep, self._clock = on_event, sleep, clock
        self._rng = rng or random.Random()
        self._lock = threading.Lock()
        self._state = [
            {
                "calls":0, 
                "successes":0, 
                "failures":0, 
                "retries":0,
                "streak":0,
                "open_until":0.0,
                "last_error":None
            } for _ in self. brains
        ]


    def generate(self,messages): 
        failure = []
        order =self._order()
        for position, i in enumerate(order): 
            for attempt in range(self.retries + 1):
                self._bump(i,"calls")
                try: 
                    result = self.brains[i].generate(messages)
                except Exception as error:
                    if is_retryable(error=error) and attempt < self.retries: 
                        delay = self._delay(attempt, error)
                        self._bump(i, "retries")
                        self._emit("retry", i, attempt=  attempt + 1, delay=round(delay, 1), error=error)
                        self._sleep(delay)
                        continue

                    failure.append((self.names[i], error))
                    self._record_failure(i, error)
                    self._emit("fallback" if position < len(order) -1 else "failed", i,error = error) 
                    break

                else: 
                    self._record_success(i)
                    self.last_provider = self.names[i]
                    self._emit("success", i, attempt = attempt + 1)

        raise AllProvidersFailed(failures=failure)


    def _order(self): 
        """Providers whose breaker is closed. If every breaker is open, try them all anyway."""
        now = self._clock()
        with self._lock: 
            open_ok = [i for i, s in enumerate(self._state) if s['open_until'] <= now]
        return open_ok  or list(range(len(self.brains)))


    def _delay(self, attempt, error): 
        hinted = _retry_after(error=error)
        if hinted is not None: 
            return min(self.max_delay, hinted)
        celling = min(self.max_delay, self.base_delay * 2 ** attempt)
        return celling / 2 + self._rng.uniform(0, celling / 2)

    def _bump(self, i, key): 
        with self._lock: 
            self._state[i][key] += 1

    def _record_success(self,i): 
        with self._lock: 
            s = self._state[i]
            s['successes'] += 1
            s['streak'], s['open_until'] = 0,0.0

    def _record_failure(self, i, error):
        opened = False
        with self._lock:
            s = self._state[i]
            s["failures"] += 1
            s["streak"] += 1
            s["last_error"] = f"{type(error).__name__}: {str(error)[:200]}"
            if self.failure_threshold and s["streak"] >= self.failure_threshold:
                s["open_until"] = self._clock() + self.cooldown
                opened = True
        if opened:
            self._emit("circuit_open", i, error=error, cooldown=self.cooldown)

    def _emit(self, kind, i, **info):
        if self.on_event:
            try:
                self.on_event({"type": kind, "provider": self.names[i], **info})
            except Exception:                                  # a broken logger must not break the call
                pass

    # ---------- information ----------
    def status(self):
        """One row per provider: its state (closed / open) and counters."""
        now = self._clock()
        with self._lock:
            return [{"provider": self.names[i], "state": "open" if s["open_until"] > now else "closed",
                     "calls": s["calls"], "successes": s["successes"], "failures": s["failures"],
                     "retries": s["retries"], "last_error": s["last_error"]}
                    for i, s in enumerate(self._state)]


    def reset(self): 
        """Close every breaker and clear the counters."""
        with self._lock: 
            for s in self._state:
                s.update(calls = 0, successes = 0, failures = 0, retries = 0, streak = 0, open_until = 0.0, last_error = None)

