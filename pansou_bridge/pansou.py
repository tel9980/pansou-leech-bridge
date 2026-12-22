"""pansou API client."""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable

import requests

from .config import Config, normalize_url

LOG = logging.getLogger("bridge")

# --------------------------------------------------------------------------- #
# pansou client
# --------------------------------------------------------------------------- #
class PansouClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.session = requests.Session()
        if cfg.requests_proxies:
            self.session.proxies.update(cfg.requests_proxies)
        if cfg.pansou_token:
            self.session.headers.update(
                {"Authorization": f"Bearer {cfg.pansou_token}"}
            )

    def _request(self, method: str, path: str, **kwargs):
        """HTTP request with retries and exponential backoff on failures."""
        url = f"{self.cfg.pansou_url}{path}"
        retries = max(1, self.cfg.pansou_retries)
        for attempt in range(1, retries + 1):
            try:
                if method == "POST":
                    resp = self.session.post(url, **kwargs)
                else:
                    resp = self.session.get(url, **kwargs)
                if getattr(resp, "status_code", 200) >= 500 and attempt < retries:
                    raise requests.HTTPError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                if attempt >= retries:
                    raise
                delay = min(30.0, 0.5 * (2 ** (attempt - 1)))
                LOG.warning(
                    "pansou %s %s failed (attempt %s/%s): %s; retry in %.1fs",
                    method, path, attempt, retries, exc, delay,
                )
                time.sleep(delay)
        raise RuntimeError("unreachable")  # pragma: no cover

    def health(self) -> dict:
        resp = self._request("GET", "/api/health", timeout=self.cfg.request_timeout)
        return resp.json()

    def search(self, keyword: str) -> list[dict[str, str]]:
        payload: dict[str, Any] = {
            "kw": keyword,
            "res": self.cfg.res,
            "src": self.cfg.src,
            "refresh": self.cfg.refresh,
        }
        if self.cfg.channels:
            payload["channels"] = self.cfg.channels
        if self.cfg.plugins:
            payload["plugins"] = self.cfg.plugins
        if self.cfg.cloud_types:
            payload["cloud_types"] = self.cfg.cloud_types
        if self.cfg.filter_include or self.cfg.filter_exclude:
            payload["filter"] = {
                "include": self.cfg.filter_include,
                "exclude": self.cfg.filter_exclude,
            }
        resp = self._request(
            "POST", "/api/search", json=payload,
            timeout=self.cfg.request_timeout,
        )
        data = resp.json()

        links: list[dict[str, str]] = []
        for dtype, group in (data.get("merged_by_type") or {}).items():
            for item in group or []:
                if item.get("url"):
                    links.append({
                        "url": item["url"],
                        "password": item.get("password", ""),
                        "type": dtype,
                        "note": item.get("note", ""),
                    })
        for item in data.get("results") or []:
            for link in item.get("links") or []:
                if link.get("url"):
                    links.append({
                        "url": link["url"],
                        "password": link.get("password", ""),
                        "type": link.get("type", "unknown"),
                        "note": link.get("work_title", ""),
                    })
        return _dedupe(links)


def _dedupe(links: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for link in links:
        url = normalize_url(link["url"])
        if url and url not in seen:
            seen.add(url)
            link["url"] = url
            out.append(link)
    return out


