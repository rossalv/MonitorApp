"""HTTP client used by every monitor.

Uses ``curl_cffi`` (real Chrome TLS/HTTP2 fingerprint) when it is installed,
and falls back to the standard library otherwise, so the app always starts.
Stores such as Shopify rate-limit plain Python far harder than a browser, so
``curl_cffi`` is strongly recommended (see ``INSTALL_CURL_CFFI``).

Redirects are followed by hand, so a monitored site can't point the app at this
computer's own services (see ``_check_redirect``).
"""

from __future__ import annotations

import gzip
import http.client
import http.cookiejar
import ipaddress
import json as _json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from .proxies import Proxy, ProxyRotator
from .util import scrub_surrogates

try:  # optional dependency
    from curl_cffi import requests as _cr
    _CURL_ERRORS: tuple = tuple(
        e for e in (getattr(getattr(_cr, "exceptions", None), "RequestException", None),
                    getattr(_cr, "RequestsError", None)) if isinstance(e, type)
    ) or (Exception,)
    HAVE_CURL_CFFI = True
except Exception:  # pragma: no cover - depends on the machine
    _cr = None
    _CURL_ERRORS = ()
    HAVE_CURL_CFFI = False

CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")

BROWSER_HEADERS = {
    "User-Agent": CHROME_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
}

IMPERSONATE_CHOICES = ("chrome", "edge", "safari", "firefox")
MAX_REDIRECTS = 10
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # holds main.py (and .venv)


def curl_cffi_install_command(platform: str = sys.platform, prefix: str = sys.prefix,
                              base_prefix: str = sys.base_prefix, executable: str = sys.executable,
                              app_dir: str = _APP_DIR) -> str:
    """The command that installs curl_cffi into the Python running this app (run from
    the app folder). run.bat / run.sh use their own .venv, which ``py -m pip`` would miss."""
    win = platform == "win32"
    if prefix == base_prefix:
        python = "py" if win else "python3"
    elif _same_path(prefix, os.path.join(app_dir, ".venv")):
        python = r".venv\Scripts\python" if win else ".venv/bin/python"
    else:  # some other virtual environment
        python = f'"{executable}"' if " " in executable else executable
    return f"{python} -m pip install curl_cffi"


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


INSTALL_CURL_CFFI = curl_cffi_install_command()


class HttpError(Exception):
    """The server answered, but with an error status."""

    def __init__(self, status: int, url: str, message: str = ""):
        self.status = status
        self.url = url
        super().__init__(message or f"HTTP {status} from {_short(url)}")


class RateLimited(HttpError):
    """429 / 430: the store is throttling or blocking us. Back off and rotate."""

    def __init__(self, status: int, url: str, retry_after: float | None = None):
        self.retry_after = retry_after
        label = "rate limited" if status == 429 else "blocked"
        extra = f", retry after {retry_after:.0f}s" if retry_after else ""
        super().__init__(status, url, f"HTTP {status} ({label}) from {_short(url)}{extra}")


class NetworkError(Exception):
    """Could not get an answer at all: DNS, timeout, refused, bad proxy."""


def _short(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc}{parts.path}"


def _retry_after(headers: dict[str, str]) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class Response:
    def __init__(self, status: int, headers: dict[str, str], content: bytes, url: str,
                 elapsed_ms: int, proxy: Proxy | None, encoding: str | None = None):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.content = content
        self.url = url
        self.elapsed_ms = elapsed_ms
        self.proxy = proxy
        self._encoding = encoding

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        enc = self._encoding or "utf-8"
        ctype = self.headers.get("content-type", "")
        if "charset=" in ctype:
            enc = ctype.split("charset=", 1)[1].split(";")[0].strip() or enc
        try:
            return self.content.decode(enc, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        text = self.text
        data = _json.loads(text)
        # An escaped lone surrogate ("\ud83d", half an emoji) would break every place
        # the text goes later (log file, Discord, the UI): replace it here, at the source.
        return scrub_surrogates(data) if _SURROGATE_ESCAPE.search(text) else data

    def raise_for_status(self) -> "Response":
        if self.status in (429, 430):
            raise RateLimited(self.status, self.url, _retry_after(self.headers))
        if self.status >= 400:
            raise HttpError(self.status, self.url)
        return self


_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")


def _with_params(url: str, params: dict | None) -> str:
    if not params:
        return url
    parts = urlsplit(url)
    query = urlencode(params, doseq=True)
    query = f"{parts.query}&{query}" if parts.query else query
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


class HttpClient:
    """One per task. Without proxies it keeps cookies between requests like a browser tab.

    Through a proxy every request is a new visitor: no cookies, new connection. Shopify answers
    403 (a bot check) when one visitor's cookies come from several IPs, and also when a proxy's
    IP keeps the same cookies and connection for a few minutes."""

    def __init__(self, *, rotator: ProxyRotator | None = None, prefer: str = "auto",
                 impersonate: str = "chrome", timeout: float = 20.0,
                 log: Callable[[str, str], None] | None = None):
        self.rotator = rotator or ProxyRotator([])
        self.timeout = timeout
        self.impersonate = impersonate if impersonate in IMPERSONATE_CHOICES else "chrome"
        self._log = log or (lambda level, msg: None)
        use_curl = HAVE_CURL_CFFI and prefer in ("auto", "curl_cffi")
        if prefer == "curl_cffi" and not HAVE_CURL_CFFI:
            self._log("warning", "curl_cffi is not installed; using plain Python HTTP. "
                                 f"Install it with: {INSTALL_CURL_CFFI}")
        self.backend = "curl_cffi" if use_curl else "urllib"
        self._session = None
        self._cookies = http.cookiejar.CookieJar()
        self._openers: dict[str, urllib.request.OpenerDirector] = {}
        self.last_proxy: Proxy | None = None

    # -- public API --------------------------------------------------------------
    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            timeout: float | None = None, allow_redirects: bool = True) -> Response:
        return self.request("GET", url, params=params, headers=headers, timeout=timeout,
                            allow_redirects=allow_redirects)

    def post(self, url: str, *, json: Any = None, data: bytes | str | None = None,
             headers: dict | None = None, timeout: float | None = None) -> Response:
        return self.request("POST", url, json=json, data=data, headers=headers, timeout=timeout)

    def request(self, method: str, url: str, *, params: dict | None = None,
                headers: dict | None = None, json: Any = None, data: bytes | str | None = None,
                timeout: float | None = None, allow_redirects: bool = True) -> Response:
        proxy = self.rotator.next()
        self.last_proxy = proxy
        timeout = timeout or self.timeout
        full_url = _with_params(url, params)
        try:
            if self.backend == "curl_cffi":
                resp = self._curl(method, full_url, headers, json, data, timeout, allow_redirects, proxy)
            else:
                resp = self._urllib(method, full_url, headers, json, data, timeout, proxy, allow_redirects)
        except NetworkError:
            if proxy is not None:
                self.rotator.penalize(proxy, 30)
            raise
        if resp.status in (429, 430) and proxy is not None:
            self.rotator.penalize(proxy, _retry_after(resp.headers) or 60)
        return resp

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    @property
    def proxy_label(self) -> str:
        return self.last_proxy.masked if self.last_proxy else "localhost"

    # -- curl_cffi backend -------------------------------------------------------
    def _curl(self, method, url, headers, json, data, timeout, allow_redirects, proxy) -> Response:
        if proxy is not None:
            with _cr.Session(impersonate=self.impersonate) as session:
                return self._curl_send(session, method, url, headers, json, data, timeout, allow_redirects, proxy)
        if self._session is None:
            self._session = _cr.Session(impersonate=self.impersonate)
        return self._curl_send(self._session, method, url, headers, json, data, timeout, allow_redirects, None)

    def _curl_send(self, session, method, url, headers, json, data, timeout, allow_redirects, proxy) -> Response:
        start = time.perf_counter()
        for _ in range(MAX_REDIRECTS + 1):
            try:
                r = session.request(
                    method, url, headers=headers or None, json=json, data=data, timeout=timeout,
                    allow_redirects=False, proxy=proxy.url if proxy else None,
                )
            except _CURL_ERRORS as exc:
                raise NetworkError(_describe_curl_error(exc, proxy)) from None
            location = r.headers.get("location")
            if not allow_redirects or r.status_code not in _REDIRECT_CODES or not location:
                break
            # Followed here, not by curl, so every hop is checked.
            next_url = urljoin(url, location)
            _check_redirect(r.status_code, url, next_url)
            if r.status_code == 303 or (r.status_code in (301, 302) and method == "POST"):
                method, json, data = "GET", None, None
            url = next_url
        else:
            raise NetworkError(f"Too many redirects{_via(proxy)}")
        elapsed = int((time.perf_counter() - start) * 1000)
        return Response(r.status_code, dict(r.headers), r.content, str(r.url), elapsed, proxy)

    # -- urllib backend ----------------------------------------------------------
    def _opener(self, proxy: Proxy | None, allow_redirects: bool = True) -> urllib.request.OpenerDirector:
        key = f"{proxy.url if proxy else ''}|{allow_redirects}"
        opener = self._openers.get(key) if proxy is None else None
        if opener is None:
            if proxy is not None and proxy.scheme not in ("http", "https"):
                raise NetworkError(f"{proxy.scheme} proxies need curl_cffi (install it with: {INSTALL_CURL_CFFI})")
            handlers: list = [urllib.request.HTTPCookieProcessor(
                self._cookies if proxy is None else http.cookiejar.CookieJar())]
            handlers.append(urllib.request.ProxyHandler(
                {"http": proxy.url, "https": proxy.url} if proxy else {}))
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
            handlers.append(_Redirects(follow=allow_redirects))
            opener = urllib.request.build_opener(*handlers)
            if proxy is None:
                self._openers[key] = opener
        return opener

    def _urllib(self, method, url, headers, json, data, timeout, proxy, allow_redirects=True) -> Response:
        hdrs = dict(BROWSER_HEADERS)
        hdrs.update(headers or {})
        body = None
        if json is not None:
            body = _json.dumps(json).encode()
            hdrs.setdefault("Content-Type", "application/json")
        elif data is not None:
            body = data.encode() if isinstance(data, str) else data
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        start = time.perf_counter()
        try:
            try:
                with self._opener(proxy, allow_redirects).open(req, timeout=timeout) as r:
                    raw, status, rh, final = r.read(), r.status, dict(r.headers), r.geturl()
            except urllib.error.HTTPError as exc:
                raw, status, rh, final = exc.read(), exc.code, dict(exc.headers or {}), url
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError,
                OSError, http.client.HTTPException) as exc:
            raise NetworkError(_describe_os_error(getattr(exc, "reason", exc), url, proxy)) from None
        elapsed = int((time.perf_counter() - start) * 1000)
        return Response(status, rh, _decompress(raw, rh), final, elapsed, proxy)


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Checks every redirect; with ``follow=False`` hands the 3xx back as the response."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, follow: bool = True):
        self.follow = follow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.follow:
            return None
        try:
            _check_redirect(code, req.full_url, newurl)
        except HttpError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_loopback_host(host: str | None) -> bool:
    host = (host or "").strip("[]").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:  # 127.1, 2130706433, 0x7f000001: shorthand forms that still mean 127.0.0.1
            ip = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _check_redirect(status: int, from_url: str, to_url: str) -> None:
    """Refuse a redirect from a site to this computer: a monitored page could otherwise
    send the monitor to MonitorApp's own API (or another local service) and have the
    answer posted to Discord."""
    if _is_loopback_host(urlsplit(to_url).hostname) and not _is_loopback_host(urlsplit(from_url).hostname):
        raise HttpError(status, from_url, f"Refused a redirect from {_short(from_url)} to this computer "
                                          f"({_short(to_url)})")


def _decompress(raw: bytes, headers: dict[str, str]) -> bytes:
    enc = {k.lower(): v for k, v in headers.items()}.get("content-encoding", "").lower()
    try:
        if enc == "gzip":
            return gzip.decompress(raw)
        if enc == "deflate":
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, EOFError, zlib.error):
        return raw
    return raw


# Plain-English text for the curl errors people actually hit.
_CURL_CODES = {
    5: "Couldn't find the proxy's address",
    6: "Couldn't find the site's address (DNS)",
    7: "Couldn't connect",
    16: "HTTP/2 connection error",
    18: "The connection closed before the page finished",
    28: "Timed out",
    35: "Secure connection (TLS) failed",
    47: "Too many redirects",
    52: "The server sent nothing back",
    55: "Connection dropped while sending",
    56: "Connection dropped",
    60: "The site's certificate isn't trusted",
    97: "Proxy refused the connection (check its login)",
}


def _via(proxy: Proxy | None) -> str:
    return f" via proxy {proxy.masked}" if proxy else ""


def _describe_curl_error(exc: Exception, proxy: Proxy | None) -> str:
    raw = str(exc)
    if proxy is not None and proxy.password:
        raw = raw.replace(proxy.password, "***")
    m = re.search(r"curl: \((\d+)\)", raw)
    if m and int(m.group(1)) in _CURL_CODES:
        return f"{_CURL_CODES[int(m.group(1))]}{_via(proxy)} (curl error {m.group(1)})"
    detail = raw.split(" See https://curl.se")[0].replace("Failed to perform, ", "").strip()
    return f"{detail[:200]}{_via(proxy)}"


def _describe_os_error(reason: object, url: str, proxy: Proxy | None) -> str:
    if isinstance(reason, (socket.timeout, TimeoutError)):
        text = "Timed out"
    elif isinstance(reason, ConnectionRefusedError):
        text = "Couldn't connect (connection refused)"
    elif isinstance(reason, socket.gaierror):
        text = "Couldn't find the proxy's address" if proxy else "Couldn't find the site's address (DNS)"
    elif isinstance(reason, ConnectionResetError):
        text = "Connection dropped"
    elif isinstance(reason, http.client.IncompleteRead):
        text = "The connection closed before the page finished"
    elif isinstance(reason, http.client.HTTPException):
        text = "The server sent a response that isn't valid HTTP"
    elif isinstance(reason, ssl.SSLError):
        text = f"Secure connection (TLS) failed: {getattr(reason, 'reason', None) or reason}"
    else:
        text = f"{type(reason).__name__}: {reason}"
        if proxy is not None and proxy.password:
            text = text.replace(proxy.password, "***")
    return f"{text}{_via(proxy)}"
