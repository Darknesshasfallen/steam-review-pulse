"""Pay-Per-Event hooks.

The Actor charges two events:

``review-fetched``   $0.0008 per review written to the dataset
``score-snapshot``   $0.02 per analysis snapshot

Charging must never break a run. Outside Apify (local dev, pytest, the MCP server, CI) the
Apify SDK is absent or not in a run context, so every call degrades to a local ledger entry
that is reported in the run summary instead of being raised.
"""

from __future__ import annotations

import os

EVENT_PRICES_USD = {
    "review-fetched": 0.0008,
    "score-snapshot": 0.02,
}


class Meter:
    """Charge helper with local accounting and a hard no-raise contract."""

    def __init__(self) -> None:
        self.local: dict[str, int] = {}
        self.charged: dict[str, int] = {}
        self.failures = 0
        self.capped = 0
        self._actor = None
        self._resolved = False
        self._warned = False

    # ------------------------------------------------------------------ setup
    def _resolve(self):
        if self._resolved:
            return self._actor
        self._resolved = True
        if os.environ.get("STEAM_PULSE_DISABLE_CHARGING") == "1":
            return None
        try:  # pragma: no cover - exercised only inside the Apify runtime
            from apify import Actor  # type: ignore

            self._actor = Actor
        except Exception:
            self._actor = None
        return self._actor

    # ----------------------------------------------------------------- charge
    async def charge(self, event_name: str, count: int = 1) -> bool:
        """Charge ``count`` units of ``event_name``. Returns True when Apify accepted it."""
        if count <= 0:
            return False
        if event_name not in EVENT_PRICES_USD:
            raise ValueError("unknown PPE event %r" % (event_name,))
        actor = self._resolve()
        if actor is None:
            self.local[event_name] = self.local.get(event_name, 0) + count
            return False
        try:  # pragma: no cover - exercised only inside the Apify runtime
            await actor.charge(event_name=event_name, count=count)
            self.charged[event_name] = self.charged.get(event_name, 0) + count
            return True
        except Exception as exc:
            self.failures += 1
            if not self._warned:
                self._warned = True
                try:
                    actor.log.warning("PPE charge failed (%s); continuing", exc)
                except Exception:
                    print("[ppe] charge failed: %s" % exc)
            self.local[event_name] = self.local.get(event_name, 0) + count
            return False

    # ----------------------------------------------------------------- totals
    @staticmethod
    def price(event_name: str, count: int) -> float:
        return EVENT_PRICES_USD.get(event_name, 0.0) * max(0, count)

    def spent_usd(self) -> float:
        """Upper bound of what has been (or locally would have been) charged this run."""
        total = sum(EVENT_PRICES_USD[k] * v for k, v in self.charged.items())
        total += sum(EVENT_PRICES_USD[k] * v for k, v in self.local.items())
        return round(total, 8)

    # ---------------------------------------------------------------- summary
    def summary(self) -> dict:
        charged_cost = round(sum(EVENT_PRICES_USD[k] * v for k, v in self.charged.items()), 6)
        local_cost = round(sum(EVENT_PRICES_USD[k] * v for k, v in self.local.items()), 6)
        return {
            "charged": dict(self.charged),
            "local_only": dict(self.local),
            "failures": self.failures,
            "capped_charges": self.capped,
            # billed at the platform (real PPE events) vs events that only existed locally
            "billable_usd": charged_cost,
            "local_only_usd": local_cost,
            "estimated_cost_usd": round(charged_cost + local_cost, 6),
            "prices": dict(EVENT_PRICES_USD),
        }
