"""Per-engine profile: where the results live and what must hold for them.

Field names come from SearchApi's public docs (google, bing, amazon_search, youtube).
Calibrate `min_results` after the first real runs: the values below are a
conservative starting point, not a measured baseline.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class EngineProfile:
    name: str
    results_key: str            # array holding the ranked results
    id_field: str               # stable identity of a result (for churn stats)
    required_fields: tuple      # must be present & non-empty on every item
    link_hosts: tuple = ()      # allowed host suffixes for `link` (empty = any public host)
    min_results: int = 5
    # "results": positions run 1..n inside `results_key`.
    # "page": positions are page-wide, shared with sibling blocks (e.g. YouTube numbers
    # videos, playlists and shorts in one sequence), so continuity is checked on the union.
    position_scope: str = "results"
    # Top-level keys whose disappearance is a contract break (not a SERP-feature change)
    contract_keys: tuple = ("search_metadata", "search_parameters")
    extra: dict = field(default_factory=dict)


PROFILES = {
    "google": EngineProfile(
        name="google",
        results_key="organic_results",
        id_field="link",
        required_fields=("position", "title", "link"),
    ),
    "bing": EngineProfile(
        name="bing",
        results_key="organic_results",
        id_field="link",
        required_fields=("position", "title", "link"),
    ),
    "amazon_search": EngineProfile(
        name="amazon_search",
        results_key="organic_results",
        id_field="asin",
        required_fields=("position", "asin", "title", "link"),
        link_hosts=("amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.ca"),
    ),
    "youtube": EngineProfile(
        name="youtube",
        results_key="videos",
        id_field="id",
        required_fields=("position", "id", "title", "link"),
        link_hosts=("youtube.com",),
        # Seen live on 2026-12-10: videos 1,2,3,7,… with playlists 4,5,6,8,… and shorts 13.
        position_scope="page",
    ),
}


def get_profile(engine: str) -> EngineProfile:
    try:
        return PROFILES[engine]
    except KeyError as exc:
        raise ValueError(f"No profile for engine {engine!r}") from exc
