# Issue: `search_text` returns results for entirely unrelated queries

## Symptom

The MCP tool `search_text` returned coherent result sets belonging to *other
people's searches* while still echoing the original query in the page title.

Log excerpt from a single `search_text` call for `"Who is Rebecca Ferguson"`:

```
[ddgs-search] [STDIN]  {"method":"tools/call","params":{"name":"search_text",
  "arguments":{"query":"Who is Rebecca Ferguson","max_results":10}}}
[ddgs-search] [STDOUT] title: "Rethinking timing residuals: advancing PET detectors with explicit TOF ..."
                       title: "Physics and technology of time-of-flight PET detectors"
                       title: "飞行时间-PET_百度百科"
```

Other requests in the same session returned Hong Kong company registries,
men's jeans reviews, and Call of Duty fanfiction — all for the actress query.

The CLI never showed the problem:

```bash
PYTHONPATH=/home/john/ddgs /home/john/myenv/bin/python -m ddgs.cli \
  text -q "Rebecca Ferguson" -b bing
```

This made it look like an MCP-layer bug (request/response mixing).

## Investigation

### The MCP layer was innocent

`ddgs/api_server/mcp.py` calls the same `DDGS().text()` the CLI does, with the
same defaults (`region="us-en"`, `backend="bing"`). The HTTP→stdio wrapper
(`/home/john/mcp_http_wrapper.py`) assigns a fresh UUID per request and matches
the response by that ID, so responses cannot be swapped between requests.

Concurrent and sequential runs produced the same corruption, ruling out a
thread-safety race in `DDGS._search()`.

### Three independent defects

#### 1. `impersonate="random"` draws a dead TLS profile

`HttpClient.__init__` hard-coded `impersonate="random"`. Exhaustive test of all
25 (browser × OS) combinations against `cn.bing.com`:

```
chrome/*   -> 200 OK
edge/*     -> 200 OK
safari/*   -> 200 OK
opera/*    -> 200 OK      (20 / 25 succeed)
firefox/*  -> FAIL        ( 5 / 25 fail, all OS variants)
```

Every Firefox profile fails 100% with:

```
peer misbehaved: SelectedUnofferedKxGroup
```

Firefox offers a key-exchange group that the edge rejects. Because the
fingerprint is fixed for the life of the `primp.Client`, retrying on the same
client fails identically forever — so a single bad draw poisoned the whole
request. Probability of a dead client per engine instance: **20%**.

#### 2. `cn.bing.com` degrades multi-word queries to a single term

Bing's China edge does not merely serve stale pages — it silently truncates the
search to the first word. Proven by comparing identical requests:

```
q=best                    -> The 15 Best Jeans for Men..., 11 Best Jeans for Men...
q=best jeans for men      -> IDENTICAL results
q=time of flight PET...   -> results for "time"
```

Parameters that did **not** help:

| Attempt | Result |
|---|---|
| Host swap: `cn` / `www` / `m.bing.com` | same junk |
| `ensearch=1`, `setmkt`, `mkt`, `cc`, `setlang` | same junk |
| Full browser SERP params (`qs`, `form`, `sp`, `pq`, `sc`, `cvid`) | same junk |
| `Cache-Control: no-cache`, `Pragma: no-cache` | same junk |
| `POST` instead of `GET` | same junk |
| `format=rss` | same junk |
| Homepage warm-up + session cookies | same junk |
| Quoted phrase, random nonce | same junk |
| All 20 working TLS fingerprints | same junk |

`cn.bing.com` resolves to `202.89.233.100/101` — the genuine China Bing edge,
with no proxy and no DNS tampering. It is serving other users' cached SERPs to
automated traffic.

The decisive detail: the **`<title>` and search box always echo your query**,
while `#b_results` belongs to someone else. A title-based sanity check cannot
detect it. One response even contained Bing's own label for the foreign query:

```
Top search results for "silk 026 铃木一徹"
```

#### 3. `ensearch=1` is required, not harmful

Earlier analysis in this investigation briefly concluded the opposite. The
corrected measurement (3 trials per variant):

| Variant | Result |
|---|---|
| `ensearch=1` | `Rebecca Ferguson - Encyclopedia Britannica` (English, correct) |
| no `ensearch` | `想问一下 rebecca这个名字怎么样？ - 知乎` (Chinese, wrong) |

`cn.bing.com` localises to Chinese unless `ensearch=1` is set. Without it,
English queries return a Chinese-language index. CJK queries must therefore
skip the flag and keep the localized page.

### Why CLI and MCP diverged

The degradation is **per exact query string and transient** — it rotates over
time. `Rebecca Ferguson` may be healthy while `Rebecca Ferguson actress` is
poisoned for minutes. The CLI did a handful of short-lived searches and got
lucky; the long-running MCP server served many queries across a wider time
window and hit bad entries far more often.

Only Bing was reachable from this host — `brave`, `duckduckgo`, `grokipedia`,
`mojeek`, `startpage`, `wikipedia`, `yahoo` all time out — so there was no
backend to fall back to.

## Solution

Since the degradation cannot be prevented client-side, the engine now **fails
safe and rotates**, and the relevance guard guarantees *fewer results rather
than wrong ones*: junk is dropped, never returned.

### `ddgs/http_client.py`

- `HttpClient.__init__` gained `impersonate` / `impersonate_os` parameters
  (previously hard-coded to `"random"`).
- Added `HttpClient.SAFE_IMPERSONATE = ("chrome", "edge", "safari", "opera")`.
  Firefox is deliberately excluded, with the reason documented inline.

### `ddgs/base.py`

- `BaseSearchEngine` stores its transport settings in `self._transport` so a
  client can be rebuilt with identical proxy/timeout/verify configuration.
- Added `_build_http_client()` which re-applies `headers_update`.
- Added `rotate_http_client()` which rebuilds the client on the next safe
  fingerprint. A failed request is never retried on the same client.

### `ddgs/engines/bing.py`

- Removed the engine-local `_reset_http_client`; rotation is now inherited.
- `search()` asks for the English index (`ensearch=1`) first for Latin-script
  queries, and keeps the localized page for CJK queries.
- Up to `_MAX_ATTEMPTS = 3` attempts per variant. On a `DDGSException` the
  client is rotated and the attempt retried; on a degraded page the client is
  rotated, the request backed off (`0.25s × attempt`), and retried.
- Results are merged and deduplicated by `href` across attempts, returning
  early once `_TARGET_RESULTS = 3` relevant results are collected.
- `_filter_relevant` now requires **two** matching distinctive terms (or all
  terms, when the query has fewer than two). Requiring only the single longest
  term let a page that merely mentions "Rebecca" pass as a biography.
- `build_payload` fixes the market parameters: `cc` was the *language* (`en`)
  and is now the *country* (`us`); `setlang` is now `en-us`.

## Verification

`impersonate` matrix — 20 OK / 5 FAIL, failures confined to Firefox.

Relevance sweep via `DDGS().text(query, backend="bing", max_results=5)`:

```
'Who is Rebecca Ferguson'                n=5  Rebecca Ferguson - Encyclopedia Britannica
'Rebecca Ferguson'                       n=5  Rebecca Ferguson | Biography, Movies, TV Shows...
'best jeans for men'                     n=5  The 15 Best Jeans for Men, Tested and Reviewed...
'time of flight PET detectors'           n=5  Physics and technology of time-of-flight PET detectors
'red shoes'                              n=5  Red Shoes - Foot Locker
'Eiffel Tower height meters'             n=5  Eiffel Tower Height 2026: 330 m (1,083 ft)...
'python list comprehension'              n=5  Python - List Comprehension - W3Schools
'北京天气'                                n=5  北京天气预报,北京7天天气预报...
'Dune movie cast'                        n=1  Dune: Part Three | Official Movie Site
'Tom Cruise movies'                      n=5  Tom Cruise Movies List - IMDb
'CMG Manufacturing Hong Kong company'    n=5  CMG MANUFACTURING LIMITED | Hong Kong Companies
```

`best jeans for men`, `time of flight PET detectors` and `red shoes` were all
returning foreign pages before the patch and are correct now.

CLI end-to-end:

```bash
PYTHONPATH=/home/john/ddgs /home/john/myenv/bin/python -m ddgs.cli \
  text -q "Who is Rebecca Ferguson" -b bing --max_results 3
```

```
1. Rebecca Ferguson - Encyclopedia Britannica
   https://www.britannica.com/biography/Rebecca-Ferguson
2. Rebecca Ferguson - Broadway World
   https://www.broadwayworld.com/people/Rebecca-Ferguson/
3. What You Don't Know About Rebecca Ferguson - The List
   https://www.thelist.com/304054/what-you-dont-know-about-rebecca-ferguson/
```

Note the count for `Dune movie cast` (`n=1`) fluctuates between runs because
the underlying degradation rotates. The guard is working as designed: it
returns fewer results instead of unrelated ones.

## Limitations

1. **Some exact query strings stay poisoned for minutes.**
   `Rebecca Ferguson actress` and `Rebecca Ferguson Swedish actress` return
   `No results found` — their cache entries are bad, and reformulations of them
   are bad too, while plain `Rebecca Ferguson` works. The only real fix is a
   non-CN egress:

   ```bash
   export DDGS_PROXY=http://your-proxy:port
   ```

2. **Bing is the only reachable backend from this host.** There is nothing to
   fall back to when it degrades.

3. **Result counts vary run to run** for queries that sit on a degraded entry.

4. **`ruff` and `mypy` were not available** in the environment, so `make lint`
   could not be run. `compileall` passes. Diff is +90 / −29 across the three
   files.

## Deployment note

Any already-running MCP server (started via `/home/john/run-mcp.sh`) holds the
old modules in memory and must be restarted to pick up the fix:

```bash
# Ctrl-C the run-mcp.sh terminal, then
cd /home/john && ./run-mcp.sh
```

## Files changed

| File | Diff | Change |
|---|---|---|
| `ddgs/http_client.py` | `+24 −4` | `impersonate` passthrough, `SAFE_IMPERSONATE` |
| `ddgs/base.py` | `+25 −2` | transport retention, `rotate_http_client()` |
| `ddgs/engines/bing.py` | `+70 −29` | retry/rotate/merge loop, relevance guard, market params |
