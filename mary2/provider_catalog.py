"""Resolve OpenRouter response names against the official provider directory."""
from threading import Lock
from time import monotonic
import logging

import requests

_URL = "https://openrouter.ai/api/v1/providers"
_lock = Lock()
_expires = 0.0
_names = {}
_log = logging.getLogger(__name__)


def _index(rows):
    matches = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str):
            continue
        slug = row["slug"].strip().split("/", 1)[0]
        if not slug:
            continue
        for key in (row.get("name"), slug):
            if isinstance(key, str) and key.strip():
                matches.setdefault(key.strip().casefold(), set()).add(slug)
    return {key: next(iter(values)) for key, values in matches.items() if len(values) == 1}


def provider_slug(name, api_key):
    """Cache public names only. Never derive a slug from an unverified display name."""
    global _expires, _names
    if not isinstance(name, str) or not name.strip():
        return None
    with _lock:
        if monotonic() >= _expires:
            try:
                response = requests.get(_URL, headers={"Authorization": f"Bearer {api_key}"},
                                        timeout=(2, 3), allow_redirects=False)
                response.raise_for_status()
                rows = response.json()["data"]
                if not isinstance(rows, list) or not (index := _index(rows)):
                    raise ValueError("Invalid provider list")
            except (requests.RequestException, ValueError, KeyError, TypeError):
                _log.warning("OPENROUTER_PROVIDER_CATALOG_UNAVAILABLE")
                _expires = monotonic() + 60
            else:
                _names = index
                _expires = monotonic() + 3600
        return _names.get(name.strip().casefold())
