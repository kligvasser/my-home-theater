"""Knaben: one JSON API over many indexers (YTS, The Pirate Bay, 1337x, EZTV, ...).

A single index misses whole releases: a film YTS has carried for days may never
reach The Pirate Bay. Knaben aggregates them behind a plain JSON endpoint with no
Cloudflare wall, so it covers the gaps without scraping each site.
"""

from __future__ import annotations

import re

import httpx

from ....db.models import TitleKind
from ....logging_setup import get_logger
from ..base import TorrentRelease

log = get_logger(__name__)

_HEX40 = re.compile(r"[0-9a-fA-F]{40}")
# Knaben's top-level category ids. Anime rides along with both kinds.
_MOVIES, _TV, _ANIME = 3000000, 2000000, 6000000
_PAGE_SIZE = 100


class KnabenSource:
    name = "knaben"

    def __init__(self, api_url: str, client: httpx.AsyncClient, *, timeout: float) -> None:
        self._base = api_url.rstrip("/")
        self._client = client
        self._timeout = timeout

    async def search(self, query: str, kind: TitleKind) -> list[TorrentRelease]:
        resp = await self._client.post(
            f"{self._base}/v1",
            json={
                "search_type": "100%",  # every query word must be in the name
                "search_field": "title",
                "query": query,
                "categories": [_MOVIES if kind is TitleKind.movie else _TV, _ANIME],
                "order_by": "seeders",
                "order_direction": "desc",
                "size": _PAGE_SIZE,
                "hide_unsafe": True,
                "hide_xxx": True,
            },
            timeout=self._timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        hits = body.get("hits") if isinstance(body, dict) else None
        if not isinstance(hits, list):
            return []
        out: list[TorrentRelease] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            raw_hash = str(hit.get("hash") or "")
            infohash = raw_hash.lower() if _HEX40.fullmatch(raw_hash) else None
            raw_magnet = str(hit.get("magnetUrl") or "")
            magnet = raw_magnet if raw_magnet.startswith("magnet:?") else None
            title = str(hit.get("title") or "")
            if not title or (infohash is None and magnet is None):
                continue  # a .torrent-link-only hit: nothing we can hand the client
            out.append(
                TorrentRelease(
                    source=self.name,
                    title=title,
                    # The indexer's own count lags for a new upload (0 for the first
                    # day); Knaben's live scrape of the swarm is the fresher number.
                    seeders=max(_int(hit.get("seeders")), _int(hit.get("liveSeeders"))),
                    leechers=max(_int(hit.get("peers")), _int(hit.get("livePeers"))),
                    size_bytes=_int(hit.get("bytes")) or None,
                    infohash=infohash,
                    magnet=magnet,
                )
            )
        return out


def _int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0
