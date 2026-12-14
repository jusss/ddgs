"""Bing search engine implementation."""

import base64
import re
from collections.abc import Mapping
from time import sleep, time
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from ddgs.base import BaseSearchEngine
from ddgs.exceptions import DDGSException, TimeoutException
from ddgs.results import TextResult

_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
# CJK strings have no word boundaries, so relevance is scored on shared
# character bigrams instead of whole terms. A degraded page for "复仇者联盟5
# 毁灭日 中国 上映 定档" (the 2009 film "复仇") peaks at 0.14, while every page
# that actually answers the query scores 0.56 or more *in the aggregate*.
#
# That gap is far too wide to exploit per result: the Baidu Baike page for
# 光速 shares only 0.14 with the query "光速 每秒 多少公里", because the
# query's tail is wording the page never repeats. Scoring such results
# individually dropped 16 of 180 correct hits in a sweep of 18 queries. So the
# gate is applied to the page as a whole, and individual results only have to
# clear a lenient floor.
_CJK_BIGRAM_RE = re.compile(r"[\u3400-\u9fff0-9A-Za-z]")
_CJK_MIN_OVERLAP = 0.10
# If no single result on a page reaches this, the page answers a different
# query and is discarded wholesale so another attempt can be made.
_CJK_PAGE_GATE = 0.30
# A query shorter than this has too few bigrams to score meaningfully.
_CJK_MIN_BIGRAMS = 2
# Traditional characters that commonly appear on Traditional Chinese pages for
# Simplified queries. Partial by nature: enough to stop script differences from
# scoring as zero overlap, without pulling in a full conversion dependency.
_TRAD_TO_SIMP = str.maketrans(
    "轉換為將雙設電與這說個時間樣點開關實際應該還會後裡檔視頻選擇遊",
    "转换为将双设电与这说个时间样点开关实际应该还会后里档视频选择游",
)
# Question wording that a correct page rarely repeats verbatim. Stripped before
# scoring so it cannot pad the denominator. Place and direction words (北京,
# 中国) are deliberately absent: they carry the query for city/weather searches.
_CJK_FILLER = (
    "多长时间",
    "为什么",
    "是什么",
    "哪个好",
    "怎么",
    "如何",
    "多少",
    "哪个",
    "什么",
    "多久",
    "怎样",
    "简介",
    "用法",
    "对比",
    "最新",
    "进展",
    "政策",
    "设置",
    "方法",
    "教程",
    "介绍",
    "请问",
    "一下",
    "可以",
    "哪些",
    "查询",
    "列表",
    "推荐",
)
# Enough relevant results to stop retrying, and the cap on attempts per variant.
_TARGET_RESULTS = 3
_MAX_ATTEMPTS = 3
# Pause before each retry, multiplied by the attempt number.
_BACKOFF = 0.25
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
    try:
        decoded = base64.urlsafe_b64decode(b64_part + padding)
        return decoded.decode()
    except (ValueError, UnicodeDecodeError):
        # Malformed base64 raises binascii.Error (a ValueError subclass) and
        # non-UTF-8 payload bytes raise UnicodeDecodeError. Both mean the link
        # cannot be resolved, which is "no url", not a fatal error: letting
        # either escape aborted the whole search.
        return None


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

    def build_cookies(
        self,
        query: str,  # noqa: ARG002
        region: str,
        safesearch: str,  # noqa: ARG002
        timelimit: str | None,  # noqa: ARG002
        page: int = 1,  # noqa: ARG002
        **kwargs: str,  # noqa: ARG002
    ) -> dict[str, str]:
        """Return the market cookies for a region.

        These are sent per request instead of being stored on the client.
        Storing them would tie the search to whichever client happened to be
        active when ``build_payload`` ran, and ``rotate_http_client`` builds a
        fresh client that would silently lose them.
        """
        country, lang = self.parse_region(region)
        market = f"{lang}-{country}"
        return {
            "_EDGE_CD": f"m={market}&u={market}",
            "_EDGE_S": f"mkt={market}&ui={market}",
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
        """Build a payload for the Bing search request.

        This is a pure function of its arguments: it must not touch the HTTP
        client. Market cookies are returned separately by ``build_cookies``
        and attached per request, so they survive ``rotate_http_client``.
        """
        country, lang = self.parse_region(region)
        payload = {
            "q": query,
            "cc": country,
            "setlang": f"{lang}-{country}",
        }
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
        """Return the content terms of the query, longest first.

        Every content term is kept. Truncating to the three longest made the
        requirement depend on an alphabetical tie-break at equal length, which
        dropped the term carrying the query: "Rebecca Ferguson actress
        biography" lost "rebecca" to "actress", "time of flight PET detectors"
        lost "pet", and "CMG Manufacturing Hong Kong company" lost "cmg".
        """
        tokens = {token.lower() for token in _WORD_RE.findall(query) if len(token) >= 3}
        content = tokens - _STOPWORDS
        return sorted(content or tokens, key=lambda token: (-len(token), token))

    @staticmethod
    def _cjk_bigrams(text: str) -> set[str]:
        """Return the character bigrams of a CJK string."""
        # Lower-cased so a query written "pdf" still matches a page titled "PDF".
        chars = _CJK_BIGRAM_RE.findall(text.translate(_TRAD_TO_SIMP).lower())
        return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}

    @classmethod
    def _query_bigrams(cls, query: str) -> set[str]:
        """Return the bigrams that carry the query, with filler wording removed."""
        stripped = query.translate(_TRAD_TO_SIMP)
        for word in _CJK_FILLER:
            stripped = stripped.replace(word, " ")
        return cls._cjk_bigrams(stripped)

    @classmethod
    def _cjk_overlap(cls, query_bigrams: set[str], result: TextResult) -> float:
        """Return how much of the query's bigrams a result shares."""
        return len(query_bigrams & cls._cjk_bigrams(f"{result.title} {result.body}")) / len(query_bigrams)

    @classmethod
    def _is_relevant(cls, result: TextResult, tokens: list[str], query_bigrams: set[str]) -> bool:
        """Return whether a result actually belongs to the submitted query.

        Latin queries are scored on distinctive word matches: one match is too
        weak (a page mentioning "Rebecca" is not about the actress), all is too
        strict, so two are required. CJK queries cannot use that rule because
        literal term matching rejected 8 of 10 correct results for an ordinary
        Chinese query, so shared bigram coverage is used instead.
        """
        if query_bigrams:
            if len(query_bigrams) < _CJK_MIN_BIGRAMS:
                return True
            return cls._cjk_overlap(query_bigrams, result) >= _CJK_MIN_OVERLAP
        text = f"{result.title} {result.body}"
        if not tokens:
            return True
        lowered = text.lower()
        return sum(token in lowered for token in tokens) >= min(2, len(tokens))

    @classmethod
    def _keep_relevant(
        cls,
        fetched: list[TextResult],
        tokens: list[str],
        query_bigrams: set[str],
    ) -> list[TextResult]:
        """Drop a page that answers a different query, then filter its items."""
        # Judge the page before its items. A degraded page can contain an item
        # that looks plausible on its own (a 2009 film called "复仇" against the
        # query "复仇者联盟5 毁灭日 ..."), so such a page must not be salvaged
        # by the lenient per-result floor. ``fetched`` is checked before the
        # generator so an empty page cannot reach ``max()``.
        if (
            query_bigrams
            and len(query_bigrams) >= _CJK_MIN_BIGRAMS
            and fetched
            and max(cls._cjk_overlap(query_bigrams, item) for item in fetched) < _CJK_PAGE_GATE
        ):
            return []
        return [item for item in fetched if cls._is_relevant(item, tokens, query_bigrams)]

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
    ) -> list[TextResult] | None:
        """Fetch and parse one Bing result page.

        Returns:
            The parsed results, or ``None`` when no page was obtained at all.
            An empty list means Bing did answer, but nothing could be parsed
            from it -- a distinction the caller must preserve.

        """
        payload = self.build_payload(query, region, safesearch, timelimit, page, **kwargs)
        if english:
            # ensearch=1 requests the English index on cn.bing.com, but Bing's
            # cn edge sometimes answers with a cached page for another query.
            payload["ensearch"] = "1"
        cookies = self.build_cookies(query, region, safesearch, timelimit, page, **kwargs)
        if self.search_method == "GET":
            html_text = self.request(self.search_method, self.search_url, params=payload, cookies=cookies)
        else:
            html_text = self.request(self.search_method, self.search_url, data=payload, cookies=cookies)
        if not html_text:
            return None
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
        """Search Bing, retrying until enough results pass the relevance filter.

        Returns:
            The matching results. This is an empty list when Bing answered but
            no result was relevant, so a degraded response is distinguishable
            from a failed one, which raises instead of returning ``None``.

        Raises:
            TimeoutException: A request timed out. Retrying would multiply the
                client timeout the caller is already waiting on, so the first
                timeout propagates.
            DDGSException: Every attempt failed.

        """
        cjk = bool(_CJK_RE.search(query))
        tokens = [] if cjk else self._query_tokens(query)
        query_bigrams = self._query_bigrams(query) if cjk else set()
        # cn.bing.com localizes results to Chinese unless ensearch=1 is set, so
        # Latin-script queries ask for the English index first.
        variants = (False,) if cjk else (True, False)
        merged: list[TextResult] = []
        seen: set[str] = set()
        # Whether Bing ever answered. A degraded 200 counts: the server was
        # reached, it just served an unrelated page.
        answered = False
        last_error: DDGSException | None = None
        # Flattened so the pacing is uniform: a retry gets the same backoff
        # whether it stays on the current variant or moves to the next one.
        # Nesting the loops skipped the pause on the last attempt of each
        # variant, firing six requests back to back across the transition.
        schedule = [(english, attempt) for english in variants for attempt in range(_MAX_ATTEMPTS)]
        for position, (english, attempt) in enumerate(schedule):
            try:
                fetched = self._fetch_results(query, region, safesearch, timelimit, page, english=english, **kwargs)
            except TimeoutException:
                # Deliberately not retried: the attempt already spent the whole
                # client timeout, so a retry overruns the deadline the caller
                # is blocked on and the engine is abandoned before it can
                # report anything. Partial results still beat an error.
                if merged:
                    return merged
                raise
            except DDGSException as ex:
                # A rejected TLS handshake is profile-specific, so the retry
                # has to run on a rebuilt client.
                last_error = ex
                self.rotate_http_client()
                self._pause(position, len(schedule), attempt)
                continue
            if fetched is None:
                # No page at all (a non-200, typically a blocked handshake).
                last_error = DDGSException(f"{self.name} returned no page for {query!r}")
                self.rotate_http_client()
                self._pause(position, len(schedule), attempt)
                continue
            answered = True
            self._merge(merged, seen, fetched, tokens, query_bigrams)
            if len(merged) >= _TARGET_RESULTS:
                return merged
            # A stale entry rotates over time, so pacing the retry is what
            # helps. The TLS fingerprint does not affect it, so the client is
            # deliberately left alone on this path.
            self._pause(position, len(schedule), attempt)
        if answered:
            # Bing was reached, so an empty list is an answer, not a failure.
            return merged
        if last_error is not None:
            raise last_error
        return None

    @staticmethod
    def _pause(position: int, total: int, attempt: int) -> None:
        """Pace the next attempt, unless this was the last one in the schedule."""
        if position + 1 < total:
            sleep(_BACKOFF * (attempt + 1))

    def _merge(
        self,
        merged: list[TextResult],
        seen: set[str],
        fetched: list[TextResult],
        tokens: list[str],
        query_bigrams: set[str],
    ) -> None:
        """Append the relevant items of a page, skipping ones already kept.

        A degraded page is unrelated to the query, but the same query can still
        yield usable items on a different attempt, so what did match is kept.
        """
        for result in self._keep_relevant(fetched, tokens, query_bigrams):
            if result.href not in seen:
                seen.add(result.href)
                merged.append(result)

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
                unwrapped = unwrap_bing_url(href)
                if not unwrapped:
                    # An undecodable redirect is opaque: useless to the caller,
                    # and because it is unique per response it would defeat the
                    # caller's dedup against the real url on another attempt.
                    continue
                result.href = unwrapped
            post_results.append(result)
        return post_results
