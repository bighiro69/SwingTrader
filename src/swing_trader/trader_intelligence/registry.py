from __future__ import annotations

from swing_trader.trader_intelligence.models import TraderProfile


INITIAL_TRADERS = (
    TraderProfile("mark_minervini", "Mark Minervini", ("Minervini",),
        "https://www.minervini.com/", True,
        ("Official site includes both public education and gated services; ingest only publicly accessible, permitted observations.",)),
    TraderProfile("kristjan_kullamagi", "Kristjan Kullamägi", ("Qullamaggie",),
        "https://qullamaggie.com/", True,
        ("The official site links public education/streams and states there is no alert service; a watchlist or educational reference is not a trade.",)),
    TraderProfile("brian_shannon", "Brian Shannon", ("AlphaTrends", "CMT"),
        "https://alphatrends.net/", True,
        ("Official public video/blog material is mixed with paid member content; do not ingest member-only material without authorization.",)),
    TraderProfile("william_oneil_historical", "William J. O’Neil", ("O’Neil Methodology",),
        "https://www.oneilsecurities.com/about-us/our-history", False,
        ("Historical methodology reference only. Do not generate live trader observations from methodology descriptions or proprietary IBD lists.",)),
)


class TraderRegistry:
    def __init__(self, profiles=INITIAL_TRADERS):
        self._profiles = {profile.trader_id: profile for profile in profiles}

    def add(self, profile: TraderProfile) -> None:
        if profile.trader_id in self._profiles and self._profiles[profile.trader_id] != profile:
            raise ValueError("trader_id already exists with different profile data")
        self._profiles[profile.trader_id] = profile

    def get(self, trader_id: str) -> TraderProfile | None:
        return self._profiles.get(trader_id)

    def all(self) -> tuple[TraderProfile, ...]:
        return tuple(sorted(self._profiles.values(), key=lambda item: item.trader_id))
