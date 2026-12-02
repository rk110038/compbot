"""Optional FlareSolverr fallback for the competition *listing* sites (MSE, Competitions-Time, Competition Database).

If one of those sites answers compbot's reader with a Cloudflare (or DDoS-Guard) "Just a moment..." check instead of
its list, and FLARESOLVERR_URL is set, compbot asks your FlareSolverr (a headless Chrome that waits for the check to
pass) for that one page. FlareSolverr hands back the page and the site's cookies. compbot keeps the cookies, and the
browser name FlareSolverr used (the cookies only work with it), for the rest of that read, so later pages are usually
read directly again; any page that still gets the check goes through FlareSolverr too.

Never used for entering: only the listing sites' own addresses (LISTING_DOMAINS) are ever sent to FlareSolverr. Never a
promoter's page, a link from a post or an email, or Competition Database's "Enter Here" redirects (they lead to
promoters' pages, so cdb.resolve_entry reads them with FlareSolverr paused). Getting past a listing site's check can
include FlareSolverr ticking Cloudflare's "Verify you are human" box on that check page; its separate Turnstile-token
option (tabs_till_verify) is never used. Entry forms behind a CAPTCHA or a bot check still go to your manual queue.
A form with a password in it (Competition Database's sign-in) is never sent to FlareSolverr: it logs each request.

Sources:
  Cloudflare marks every challenge page with "cf-mitigated: challenge":
    https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/
  FlareSolverr's API (v3.5.2: request.get / request.post, cookies, postData, solution.userAgent):
    https://github.com/FlareSolverr/FlareSolverr#usage
"""
from __future__ import annotations

import contextlib
import html
import logging
import re
import threading
from contextvars import ContextVar
from urllib.parse import parse_qs, urlsplit

import httpx

from ..config import get_config

log = logging.getLogger("compbot.flaresolverr")

LISTING_DOMAINS = ("moneysavingexpert.com", "competitions-time.co.uk", "competitiondatabase.co.uk")
TEST_URL = "https://www.competitions-time.co.uk/"
MAX_TIMEOUT_MS = 60_000  # FlareSolverr's own default: how long its browser waits for the check to pass
CHALLENGE_STATUSES = (403, 429, 503)
CHALLENGE_SERVERS = ("cloudflare", "ddos-guard")
# Words on a "checking your browser" page. A Cloudflare *block* page ("Sorry, you have been blocked") has none of
# them: no browser gets past that, so it isn't sent to FlareSolverr.
CHALLENGE_MARKERS = ("just a moment", "_cf_chl_opt", "cf-chl-", "checking your browser")
DROP_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}

_paused: ContextVar[bool] = ContextVar("flaresolverr_paused", default=False)
_solved_hosts: dict[str, int] = {}
_solved_lock = threading.Lock()


def solved_counts() -> dict[str, int]:
    """How many pages FlareSolverr has got past a bot check, per host, since the last reset."""
    with _solved_lock:
        return dict(_solved_hosts)


def reset_solved() -> None:
    with _solved_lock:
        _solved_hosts.clear()


def _count_solved(host: str) -> None:
    with _solved_lock:
        _solved_hosts[host] = _solved_hosts.get(host, 0) + 1


class FlareSolverrError(httpx.TransportError):
    """A listing page behind a bot check that compbot couldn't read (FlareSolverr not set up, or it failed)."""


def is_listing_host(host: str | None) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in LISTING_DOMAINS)


def _flagged(response: httpx.Response) -> bool:
    return response.headers.get("cf-mitigated", "").lower() == "challenge"


def is_challenge(response: httpx.Response) -> bool:
    """A "checking your browser" page rather than the page that was asked for."""
    if _flagged(response):
        return True
    if response.status_code not in CHALLENGE_STATUSES:
        return False
    if not any(s in response.headers.get("server", "").lower() for s in CHALLENGE_SERVERS):
        return False
    head = response.text[:30_000].lower()
    return any(m in head for m in CHALLENGE_MARKERS)


@contextlib.contextmanager
def paused():
    """Requests made inside are never sent to FlareSolverr: a bot check comes back to the caller as it is."""
    token = _paused.set(True)
    try:
        yield
    finally:
        _paused.reset(token)


def _ask(payload: dict) -> dict:
    """One command to FlareSolverr's /v1 API."""
    r = httpx.post(f"{get_config().flaresolverr_url}/v1", json=payload, timeout=MAX_TIMEOUT_MS / 1000 + 30)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400 or data.get("status") != "ok":
        raise RuntimeError(str(data.get("message") or f"HTTP {r.status_code}")[:300])
    return data


def _request_cookies(request: httpx.Request) -> list[dict]:
    """The cookies compbot holds for the site (e.g. Competition Database's sign-in), for FlareSolverr's browser. Each is
    pinned to this host: FlareSolverr opens the page before adding cookies, so if the page sent its browser to another
    site, adding them fails instead of handing them to that site. Only the first of a name is kept (the most specific
    path comes first), as FlareSolverr replaces cookies by name."""
    out, seen = [], set()
    for part in request.headers.get("cookie", "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and name not in seen:
            seen.add(name)
            out.append({"name": name, "value": value, "domain": request.url.host, "path": "/"})
    return out


def _post_data(request: httpx.Request) -> str:
    """The form as FlareSolverr reads it: it decodes with unquote, which leaves a + as a +, so spaces go as %20
    (httpx's own encoding sends a real + as %2B)."""
    return request.content.decode("utf-8").replace("+", "%20")


def _has_password(request: httpx.Request) -> bool:
    return any("pass" in name.lower() for name in parse_qs(request.content.decode("utf-8", "replace"),
                                                             keep_blank_values=True))


def _solve(request: httpx.Request) -> dict:
    payload: dict = {"cmd": "request.get", "url": str(request.url), "maxTimeout": MAX_TIMEOUT_MS}
    if request.method == "POST":
        payload.update(cmd="request.post", postData=_post_data(request))
    cookies = _request_cookies(request)
    if cookies:
        payload["cookies"] = cookies
    try:
        solution = _ask(payload).get("solution") or {}
    except (httpx.HTTPError, RuntimeError) as exc:
        raise FlareSolverrError(f"{request.url.host} showed a bot check and FlareSolverr couldn't get past it ({exc})",
                                request=request) from exc
    landed = urlsplit(solution.get("url") or str(request.url)).hostname
    if not is_listing_host(landed):
        raise FlareSolverrError(f"FlareSolverr was sent from {request.url.host} to {landed}, which isn't a listing "
                                "site, so compbot didn't use the page", request=request)
    return solution


def _set_cookie(cookie: dict, host: str) -> str:
    parts = [f"{cookie['name']}={cookie.get('value', '')}", f"Path={cookie.get('path') or '/'}"]
    domain = str(cookie.get("domain") or "")
    # Without a dot a cookie belongs to that host only, as compbot's own do. One for another host (FlareSolverr's
    # browser was redirected, e.g. from www.) names it, so it's kept only if this host may set it.
    if domain.startswith(".") or (domain and domain.lower() != host.lower()):
        parts.append(f"Domain={domain}")
    if cookie.get("secure"):
        parts.append("Secure")
    return "; ".join(parts)


def _as_response(solution: dict, request: httpx.Request) -> httpx.Response:
    """FlareSolverr's page as if the site had sent it, its cookies as Set-Cookie so the client keeps them."""
    text, ctype = solution.get("response") or "", "text/html; charset=utf-8"
    if "json" in request.headers.get("accept", "").lower():
        pre = re.search(r"(?is)<pre[^>]*>(.*?)</pre>", text)  # Chrome shows JSON wrapped in <pre>
        if pre:
            text, ctype = html.unescape(pre.group(1)), "application/json"
    headers = [("content-type", ctype)]
    headers += [("set-cookie", _set_cookie(c, request.url.host)) for c in solution.get("cookies") or []
                if c.get("name")]
    return httpx.Response(int(solution.get("status") or 200), headers=headers, content=text.encode("utf-8"),
                          request=request)


class FallbackTransport(httpx.BaseTransport):
    """Sends requests as usual. When a listing site answers with a bot check, asks FlareSolverr for that page."""

    def __init__(self, inner: httpx.BaseTransport | None = None):
        self._inner = inner or httpx.HTTPTransport()
        self._agents: dict[str, str] = {}  # host -> FlareSolverr's User-Agent, which its cookies are tied to

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        listing = is_listing_host(host)
        sent = request
        if listing and host in self._agents:
            # A copy, so the borrowed browser name isn't carried to another site when httpx follows a redirect.
            headers = request.headers.copy()
            headers["User-Agent"] = self._agents[host]
            sent = httpx.Request(request.method, request.url, headers=headers, stream=request.stream,
                                 extensions=request.extensions)
        response = self._inner.handle_request(sent)
        if not listing or _paused.get() or not (_flagged(response) or response.status_code in CHALLENGE_STATUSES):
            return response
        response.read()
        # A fresh copy (already decoded, so without content-encoding) keeps httpx's own timing and closing intact.
        response = httpx.Response(response.status_code, request=request, content=response.content,
                                  headers=[(k, v) for k, v in response.headers.multi_items()
                                           if k.lower() not in DROP_HEADERS])
        if not is_challenge(response):
            return response
        if not get_config().flaresolverr_url:
            raise FlareSolverrError(f"{host} is showing compbot a bot check (\u201cJust a moment...\u201d) instead "
                                    "of the page. Set up FlareSolverr to read it anyway: see the README", request=request)
        if request.method not in ("GET", "POST") or (
                request.method == "POST"
                and "x-www-form-urlencoded" not in request.headers.get("content-type", "").lower()):
            raise FlareSolverrError(f"{host} showed a bot check on a {request.method} request FlareSolverr can't "
                                    "send", request=request)
        if request.method == "POST" and _has_password(request):
            # FlareSolverr logs each request it gets, form and all: a password never goes to it.
            raise FlareSolverrError(f"{host} showed a bot check on its sign-in form. compbot won't send your password "
                                    "through FlareSolverr", request=request)
        log.info("%s showed a bot check on %s: asking FlareSolverr", host, request.url.path)
        solution = _solve(request)
        _count_solved(host)
        if solution.get("userAgent"):
            for h in {host, urlsplit(solution.get("url") or "").hostname or host}:
                self._agents[h] = solution["userAgent"]
        return _as_response(solution, request)

    def close(self) -> None:
        self._inner.close()


def listing_client(transport: httpx.BaseTransport | None = None, **kwargs) -> httpx.Client:
    """An httpx client for reading a listing site, with the FlareSolverr fallback."""
    return httpx.Client(transport=FallbackTransport(transport), **kwargs)


def self_test() -> tuple[bool, str]:
    """Settings page check: FlareSolverr answers, and its browser can open a listing site."""
    url = get_config().flaresolverr_url
    if not url:
        return False, ("Not set up: add the FlareSolverr service (docker-compose.flaresolverr.yml, or the block in "
                       "truenas-app.yaml). See the README.")
    try:
        version = httpx.get(f"{url}/", timeout=10).json().get("version") or "?"
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        return False, f"Couldn't reach FlareSolverr at {url} ({exc}). Is its container running?"
    try:
        solution = _ask({"cmd": "request.get", "url": TEST_URL, "maxTimeout": MAX_TIMEOUT_MS}).get("solution") or {}
    except (httpx.HTTPError, RuntimeError) as exc:
        return False, f"FlareSolverr {version} is running, but its browser couldn't open {TEST_URL} ({exc})"
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", solution.get("response") or "")
    title = re.sub(r"\s+", " ", html.unescape(title.group(1))).strip()[:80] if title else "no title"
    return True, (f"FlareSolverr {version} at {url} opened {TEST_URL} (HTTP {solution.get('status', '?')}, "
                  f"\u201c{title}\u201d).")
