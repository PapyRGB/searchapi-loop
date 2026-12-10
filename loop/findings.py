from __future__ import annotations

from dataclasses import asdict, dataclass

# error -> invariant broken: alert, keep previous baseline
# warn  -> drift vs previous snapshot: alert once, baseline rolls forward
# info  -> recorded in the report, never alerts on its own
SEVERITIES = ("error", "warn", "info")
ALERTING = {"error", "warn"}


@dataclass
class Finding:
    query_id: str
    code: str
    severity: str
    message: str
    details: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)
