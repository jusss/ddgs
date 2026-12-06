"""Bing search engine implementation."""

import base64
from collections.abc import Mapping
from time import time
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from ddgs.base import BaseSearchEngine
from ddgs.results import TextResult


def unwrap_bing_url(raw_url: str) -> str | None:
    """Decode the Bing-wrapped raw_url to extract the original url."""
    parsed = urlparse(raw_url)
    u_vals = parse_qs(parsed.query).get("u", [])
    if not u_vals:
        return None

    u = u_vals[0]
    if len(u) <= 2:
        return None

    # Drop the first two characters, pad to a multiple of 4, then decode
    b64_part = u[2:]
    padding = "=" * (-len(b64_part) % 4)
    decoded = base64.urlsafe_b64decode(b64_part + padding)
    return decoded.decode()


class Bing(BaseSearchEngine[TextResult]):
    """Bing search engine."""

    disabled = False  # !!!

    name = "bing"
    category = "text"
    provider = "bing"

    search_url = "https://www.bing.com/search"
    search_method = "GET"

    items_xpath = "//li[contains(@class, 'b_algo')]"
    elements_xpath: ClassVar[Mapping[str, str]] = {
        # Bing serves two layouts: <h2><a>..</a></h2> and <a><h2>..</h2></a>.
        "title": "normalize-space(string(.//h2))",
        "href": ".//h2/a/@href | .//a[.//h2]/@href",
        "body": ".//p//text()",
    }

    def build_payload(
        self,
        query: str,
        region: str,
        safesearch: str,  # noqa: ARG002
        timelimit: str | None,
        page: int = 1,
        **kwargs: str,  # noqa: ARG002
    ) -> dict[str, Any]:
        """Build a payload for the Bing search request."""
        country, lang = region.lower().split("-")
        # cn.bing.com: ensearch=1 forces the English index/UI while keeping the
        # Asian edge node; setlang reinforces it. Without ensearch the same host
        # returns e.g. Baidu Baike instead of IMDb.
        payload = {"q": query, "pq": query, "cc": lang, "ensearch": "1", "setlang": "en"}
        cookies = {
            "_EDGE_CD": f"m={lang}-{country}&u={lang}-{country}",
            "_EDGE_S": f"mkt={lang}-{country}&ui={lang}-{country}",
        }
        origin = "{0.scheme}://{0.netloc}".format(urlparse(self.search_url))
        self.http_client.client.set_cookies(origin, cookies)
        if timelimit:
            d = int(time() // 86400)
            code = f"ez5_{d - 365}_{d}" if timelimit == "y" else "ez" + {"d": "1", "w": "2", "m": "3"}[timelimit]
            payload["filters"] = f'ex1:"{code}"'
        if page > 1:
            payload["first"] = f"{(page - 1) * 10}"
            payload["FORM"] = f"PERE{page - 2 if page > 2 else ''}"
        return payload

    def post_extract_results(self, results: list[TextResult]) -> list[TextResult]:
        """Post-process search results."""
        post_results = []
        for result in results:
            href = (result.href or "").strip()
            title = (result.title or "").strip()
            # Rich-card/nav <li class="b_algo"> items carry no title or link.
            # They must be dropped here: ResultsAggregator dedupes on href,
            # so several empty hrefs collapse into a single result.
            if not href or not title:
                continue
            if "/aclick?" in href:
                continue
            if "/ck/a?" in href:
                result.href = unwrap_bing_url(href) or href
            post_results.append(result)
        return post_results
