"""Base class for search engines."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from functools import cached_property
from typing import Any, ClassVar, Generic, Literal, TypeVar

from lxml import html
from lxml.etree import HTMLParser as LHTMLParser

from .http_client import HttpClient
from .results import BooksResult, ImagesResult, NewsResult, TextResult, VideosResult

logger = logging.getLogger(__name__)
T = TypeVar("T")


class BaseSearchEngine(ABC, Generic[T]):
    """Abstract base class for all search-engine backends."""

    name: ClassVar[str]  # unique key, e.g. "google"
    category: ClassVar[Literal["text", "images", "videos", "news", "books"]]
    provider: ClassVar[str]  # source of the search results (e.g. "bing" for DuckDuckgo)
    disabled: ClassVar[bool] = False  # if True, the engine is disabled
    priority: ClassVar[float] = 1

    search_url: str
    search_method: ClassVar[str]  # GET or POST
    headers_update: ClassVar[Mapping[str, str]] = {}
    items_xpath: ClassVar[str]
    elements_xpath: ClassVar[Mapping[str, str]]
    elements_replace: ClassVar[Mapping[str, str]]

    def __init__(self, proxy: str | None = None, timeout: int | None = None, *, verify: bool | str = True) -> None:
        self._transport: tuple[str | None, int | None, bool | str] = (proxy, timeout, verify)
        self._impersonate_index = -1
        self.http_client = self._build_http_client()
        self.results: list[T] = []

    def _build_http_client(self, impersonate: str = "random") -> HttpClient:
        """Build an HTTP client for the configured transport settings."""
        proxy, timeout, verify = self._transport
        client = HttpClient(proxy=proxy, timeout=timeout, verify=verify, impersonate=impersonate)
        client.client.headers_update(self.headers_update)
        return client

    def rotate_http_client(self) -> None:
        """Rebuild the HTTP client with a different TLS fingerprint.

        A failed request must never be retried on the same client: HttpClient
        picks a random impersonation profile, and the profiles that a host
        rejects stay rejected for the life of that client. Rotating through
        known-good profiles also makes the retry hit a different cache entry on
        backends that serve stale result bodies per connection.
        """
        profiles = HttpClient.SAFE_IMPERSONATE
        self._impersonate_index = (self._impersonate_index + 1) % len(profiles)
        self.http_client = self._build_http_client(profiles[self._impersonate_index])

    @staticmethod
    def parse_region(region: str) -> tuple[str, str]:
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

    @property
    def result_type(self) -> type[T]:
        """Get result type based on category."""
        categories = {
            "text": TextResult,
            "images": ImagesResult,
            "videos": VideosResult,
            "news": NewsResult,
            "books": BooksResult,
        }
        return categories[self.category]

    @abstractmethod
    def build_payload(
        self,
        query: str,
        region: str,
        safesearch: str,
        timelimit: str | None,
        page: int,
        **kwargs: str,
    ) -> dict[str, Any]:
        """Build a payload for the search request."""
        raise NotImplementedError

    def build_cookies(
        self,
        query: str,  # noqa: ARG002
        region: str,  # noqa: ARG002
        safesearch: str,  # noqa: ARG002
        timelimit: str | None,  # noqa: ARG002
        page: int,  # noqa: ARG002
        **kwargs: str,  # noqa: ARG002
    ) -> dict[str, str]:
        """Build cookies for the search request.

        Cookies are attached per request rather than stored on the client.
        Storing them from ``build_payload`` would be a side effect of payload
        construction, and ``rotate_http_client`` builds a fresh client that
        silently loses anything set on the previous one.
        """
        return {}

    def request(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Make a request to the search engine."""
        resp = self.http_client.request(*args, **kwargs)
        if resp.status_code == 200:
            return resp.text
        return None

    @cached_property
    def parser(self) -> LHTMLParser:
        """Get HTML parser."""
        return LHTMLParser(remove_blank_text=True, remove_comments=True, remove_pis=True, collect_ids=False)

    def extract_tree(self, html_text: str) -> html.Element:
        """Extract html tree from html text."""
        return html.fromstring(html_text, parser=self.parser)

    def pre_process_html(self, html_text: str) -> str:
        """Pre-process html_text before extracting results."""
        return html_text

    def extract_results(self, html_text: str) -> list[T]:
        """Extract search results from html text."""
        html_text = self.pre_process_html(html_text)
        tree = self.extract_tree(html_text)
        items = tree.xpath(self.items_xpath)
        results = []
        for item in items:
            result = self.result_type()
            for key, value in self.elements_xpath.items():
                data = " ".join("".join(item.xpath(value)).split())
                result.__setattr__(key, data)
            results.append(result)
        return results

    def post_extract_results(self, results: list[T]) -> list[T]:
        """Post-process search results."""
        return results

    def search(
        self,
        query: str,
        region: str = "us-en",
        safesearch: str = "moderate",
        timelimit: str | None = None,
        page: int = 1,
        **kwargs: str,
    ) -> list[T] | None:
        """Search the engine."""
        payload = self.build_payload(
            query=query, region=region, safesearch=safesearch, timelimit=timelimit, page=page, **kwargs
        )
        cookies = self.build_cookies(
            query=query, region=region, safesearch=safesearch, timelimit=timelimit, page=page, **kwargs
        )
        request_kwargs: dict[str, Any] = {"params": payload} if self.search_method == "GET" else {"data": payload}
        if cookies:
            request_kwargs["cookies"] = cookies
        html_text = self.request(self.search_method, self.search_url, **request_kwargs)
        if not html_text:
            return None
        results = self.extract_results(html_text)
        return self.post_extract_results(results)
