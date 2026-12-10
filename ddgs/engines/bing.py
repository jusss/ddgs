"""Bing search engine implementation."""

import base64
import re
from collections.abc import Mapping
from time import sleep, time
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from ddgs.base import BaseSearchEngine
from ddgs.exceptions import DDGSException
from ddgs.results import TextResult

_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
# CJK strings have no word boundaries, so relevance is scored on shared
# character bigrams instead of whole terms. Measured on a degraded page for
# "复仇者联盟5 毁灭日 中国 上映 定档": the wrong results (a 2009 film called
# "复仇") peaked at 0.14 overlap while every correct result scored 0.29 or more.
_CJK_BIGRAM_RE = re.compile(r"[\u3400-\u9fff0-9A-Za-z]")
_CJK_MIN_OVERLAP = 0.20
# A query shorter than this has too few bigrams to score meaningfully.
_CJK_MIN_BIGRAMS = 3
# Enough relevant results to stop retrying, and the cap on attempts per variant.
_TARGET_RESULTS = 3
_MAX_ATTEMPTS = 3
# Query words that carry little topical signal on their own. They are ignored
# when picking the distinctive terms used to reject unrelated Bing pages.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "best",
        "for",
        "from",
        "how",
        "in",
        "is",
        "latest",
        "new",
        "news",
        "of",
        "on",
        "or",
        "the",
        "to",
        "today",
        "top",
        "weather",
        "what",
        "when",
        "where",
        "who",
        "why",
        "with",
    },
)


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

    search_url = "https://cn.bing.com/search"
    search_method = "GET"

    items_xpath = "//li[contains(@class, 'b_algo')]"
    elements_xpath: ClassVar[Mapping[str, str]] = {
        # Bing serves two layouts: <h2><a>..</a></h2> and <a><h2>..</h2></a>.
        "title": "normalize-space(string(.//h2))",
        "href": ".//h2/a/@href | .//a[.//h2]/@href",
        "body": ".//p//text()",
    }

    @staticmethod
    def _parse_region(region: str) -> tuple[str, str]:
        """Split a ``country-lang`` region, falling back when it is malformed.

        An LLM calling the MCP tool routinely passes ``cn``, ``zh`` or an empty
        string. Unpacking those raises ValueError and aborts the entire search,
        so anything that is not exactly two non-empty parts falls back to the
        default market instead.
        """
        parts = region.lower().split("-") if region else []
        if len(parts) == 2 and all(parts):
            return parts[0], parts[1]
        return "us", "en"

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
        country, lang = self._parse_region(region)
        payload = {
            "q": query,
            "cc": country,
            "setlang": f"{lang}-{country}",
        }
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

    @staticmethod
    def _query_tokens(query: str) -> list[str]:
        """Return the three longest content terms from the query."""
        tokens = {token.lower() for token in _WORD_RE.findall(query) if len(token) >= 3}
        content = tokens - _STOPWORDS
        return sorted(content or tokens, key=lambda token: (-len(token), token))[:3]

    @staticmethod
    def _cjk_bigrams(text: str) -> set[str]:
        """Return the character bigrams of a CJK string."""
        chars = _CJK_BIGRAM_RE.findall(text)
        return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}

    @classmethod
    def _is_relevant(cls, result: TextResult, tokens: list[str], query_bigrams: set[str]) -> bool:
        """Return whether a result actually belongs to the submitted query.

        Latin queries are scored on distinctive word matches: one match is too
        weak (a page mentioning "Rebecca" is not about the actress), all is too
        strict, so two are required. CJK queries cannot use that rule because
        literal term matching rejected 8 of 10 correct results for an ordinary
        Chinese query, so shared bigram coverage is used instead.
        """
        text = f"{result.title} {result.body}"
        if query_bigrams:
            if len(query_bigrams) < _CJK_MIN_BIGRAMS:
                return True
            overlap = len(query_bigrams & cls._cjk_bigrams(text)) / len(query_bigrams)
            return overlap >= _CJK_MIN_OVERLAP
        if not tokens:
            return True
        lowered = text.lower()
        return sum(token in lowered for token in tokens) >= min(2, len(tokens))

    def _fetch_results(
        self,
        query: str,
        region: str,
        safesearch: str,
        timelimit: str | None,
        page: int,
        *,
        english: bool,
        **kwargs: str,
    ) -> list[TextResult]:
        """Fetch and parse one Bing result page."""
        payload = self.build_payload(query, region, safesearch, timelimit, page, **kwargs)
        if english:
            # ensearch=1 requests the English index on cn.bing.com, but Bing's
            # cn edge sometimes answers with a cached page for another query.
            payload["ensearch"] = "1"
        if self.search_method == "GET":
            html_text = self.request(self.search_method, self.search_url, params=payload)
        else:
            html_text = self.request(self.search_method, self.search_url, data=payload)
        if not html_text:
            return []
        return self.post_extract_results(self.extract_results(html_text))

    def search(
        self,
        query: str,
        region: str = "us-en",
        safesearch: str = "moderate",
        timelimit: str | None = None,
        page: int = 1,
        **kwargs: str,
    ) -> list[TextResult] | None:
        """Search Bing, retrying until enough results pass the relevance filter."""
        cjk = bool(_CJK_RE.search(query))
        tokens = [] if cjk else self._query_tokens(query)
        query_bigrams = self._cjk_bigrams(query) if cjk else set()
        # cn.bing.com localizes results to Chinese unless ensearch=1 is set, so
        # Latin-script queries ask for the English index first.
        variants = (False,) if cjk else (True, False)
        merged: list[TextResult] = []
        seen: set[str] = set()
        for english in variants:
            for attempt in range(_MAX_ATTEMPTS):
                try:
                    fetched = self._fetch_results(
                        query, region, safesearch, timelimit, page, english=english, **kwargs
                    )
                except DDGSException:
                    # A rejected TLS handshake is profile-specific, so the retry
                    # has to run on a rebuilt client.
                    self.rotate_http_client()
                    continue
                # Keep what did match: a degraded page is unrelated to the
                # query, but the same query can still yield usable items on a
                # different attempt, and those are worth merging.
                for result in fetched:
                    if not self._is_relevant(result, tokens, query_bigrams):
                        continue
                    if result.href not in seen:
                        seen.add(result.href)
                        merged.append(result)
                if len(merged) >= _TARGET_RESULTS:
                    return merged
                if attempt < _MAX_ATTEMPTS - 1:
                    # Which request is answered from a stale entry rotates, so
                    # back off briefly and retry on a fresh fingerprint.
                    self.rotate_http_client()
                    sleep(0.25 * (attempt + 1))
        return merged or None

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
