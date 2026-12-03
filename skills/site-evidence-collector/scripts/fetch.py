"""Polite, read-only HTTP for the collector. Standard library only.

Politeness is enforced here rather than trusted to callers:

- one request at a time per host, however many threads ask;
- the host's ``Crawl-delay`` as the minimum interval between requests;
- an honest User-Agent that names the audit;
- at most one retry, and only for a transient failure;
- GET only. There is no code path here that can send a body.

Redirects are followed by hand, so that every hop is recorded and the caller
can refuse a hop that leaves the site or that robots.txt disallows.
"""

import datetime
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import urls

ROBOTS_TOKEN = "agent-readiness-audit"
USER_AGENT = ("agent-readiness-audit/0.1 (read-only website audit; respects robots.txt; "
              "recommend-only, never modifies the site)")

MAX_BODY_BYTES = 5 * 1024 * 1024
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
TRANSIENT_STATUSES = frozenset({502, 503, 504})
RETRY_PAUSE_S = 1.0

_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_\-]+)""", re.I)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Response:
    __slots__ = ("url", "final_url", "status", "headers", "body", "text", "content_type",
                 "redirect_chain", "error", "ttfb_ms", "connect_ms", "fetch_ms", "truncated", "fetched_at")

    def __init__(self, url):
        self.url = url
        self.final_url = url
        self.status = None
        self.headers = {}
        self.body = b""
        self.text = ""
        self.content_type = None
        self.redirect_chain = []
        self.error = None
        self.ttfb_ms = None
        self.connect_ms = None
        self.fetch_ms = None
        self.truncated = False
        self.fetched_at = utc_now()

    @property
    def ok(self):
        return self.status is not None and 200 <= self.status <= 299


# Connection setup time, measured inside the request's own connection so that no
# extra connection is ever opened. connect() covers DNS resolution, the TCP
# handshake and, for HTTPS, the TLS handshake. It is kept apart from the server's
# response time because a stall on the auditing client's network (one live run
# met a uniform ten-second stall on every page, which vanished minutes later)
# otherwise reads as a slow server. Thread-local, because different hosts are
# fetched concurrently.
_TIMING = threading.local()


class NetworkPolicy:
    """Authorize an origin before DNS and a concrete peer before connecting."""

    def __init__(self, audit_url=None, no_egress=False, allow_local=False):
        self.origin = urls.origin(audit_url) if audit_url else None
        self.no_egress = no_egress
        self.local_host = urls.host(audit_url) if allow_local and audit_url else None
        if self.local_host and self.local_host != "localhost":
            try:
                if not ipaddress.ip_address(self.local_host).is_loopback:
                    self.local_host = None
            except ValueError:
                self.local_host = None

    def permits(self, url):
        normalized = urls.normalise(url)
        if not normalized:
            return False
        same_origin = urls.origin(normalized) == self.origin
        return same_origin or (not self.no_egress and urls.host(normalized) != self.local_host)

    def connect(self, address, timeout, source_address):
        host, port = address
        local = host.lower() == self.local_host
        deadline = time.monotonic() + timeout
        peers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for _, _, _, _, sockaddr in peers:
            ip = ipaddress.ip_address(sockaddr[0])
            if getattr(ip, "ipv4_mapped", None) is not None:
                ip = ip.ipv4_mapped
            permitted = ip.is_loopback if local else ip.is_global and not ip.is_multicast
            if not permitted:
                raise PermissionError("destination address is outside the allowed network scope")
        # Connect to the checked numeric address. HTTPConnection retains the
        # original host for the HTTP Host header and HTTPS certificate validation.
        last_error = None
        for family, kind, protocol, _, sockaddr in peers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("connection deadline exhausted")
            sock = socket.socket(family, kind, protocol)
            try:
                sock.settimeout(remaining)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
        raise last_error or OSError("no usable destination address")


class _TimedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        started = time.monotonic()
        try:
            super().connect()
        finally:
            _TIMING.connect_ms = round((time.monotonic() - started) * 1000, 1)


class _TimedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        started = time.monotonic()
        try:
            super().connect()
        finally:
            _TIMING.connect_ms = round((time.monotonic() - started) * 1000, 1)


class _TimedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, policy):
        super().__init__()
        self.policy = policy

    def _connection(self, host, **kwargs):
        connection = _TimedHTTPConnection(host, **kwargs)
        connection._create_connection = self.policy.connect
        return connection

    def http_open(self, req):
        return self.do_open(self._connection, req)


class _TimedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, policy):
        super().__init__()
        self.policy = policy

    def _connection(self, host, **kwargs):
        connection = _TimedHTTPSConnection(host, **kwargs)
        connection._create_connection = self.policy.connect
        return connection

    def https_open(self, req):
        return self.do_open(self._connection, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface every 3xx to the caller instead of following it silently."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def inflate(raw, encoding, limit=MAX_BODY_BYTES):
    """Decompress a gzip or deflate body, keeping what a truncated stream yields.

    A body cut at MAX_BODY_BYTES ends mid-stream, and a one-shot decompressor
    refuses it outright, leaving compressed bytes nothing downstream can read. A
    streaming decompressor returns every byte it could inflate. A complete
    stream decompresses exactly as before; a body that is not compressed at all
    is returned unchanged.
    """
    for wbits in ((16 + zlib.MAX_WBITS,) if encoding == "gzip" else (zlib.MAX_WBITS, -zlib.MAX_WBITS)):
        decompressor = zlib.decompressobj(wbits)
        try:
            data = decompressor.decompress(raw, limit + 1)
        except zlib.error:
            continue
        return data[:limit], len(data) > limit or not decompressor.eof
    return b"", True


def _decode(body, content_type):
    charset = None
    if content_type and "charset=" in content_type.lower():
        charset = content_type.lower().split("charset=", 1)[1].split(";")[0].strip().strip('"\'')
    if not charset:
        match = _META_CHARSET.search(body[:4096])
        if match:
            charset = match.group(1).decode("ascii", "ignore").lower()
    for candidate in (charset, "utf-8"):
        if not candidate:
            continue
        try:
            return body.decode(candidate, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")


class Fetcher:
    def __init__(self, user_agent=USER_AGENT, timeout=10.0, policy=None):
        self.user_agent = user_agent
        self.timeout = timeout
        self.policy = policy or NetworkPolicy()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect,
                                                   _TimedHTTPHandler(self.policy), _TimedHTTPSHandler(self.policy))
        self._guard = threading.Lock()
        self._host_locks = {}
        self._last_request = {}
        self._delays = {}

    def set_crawl_delay(self, netloc, seconds):
        if seconds:
            self._delays[netloc.lower()] = float(seconds)

    def _lock_for(self, netloc):
        with self._guard:
            return self._host_locks.setdefault(netloc, threading.Lock())

    def get(self, url, may_follow=None, max_redirects=5, deadline=None, user_agent=None):
        """GET ``url``, following up to ``max_redirects`` hops ``may_follow`` permits."""
        chain = []
        current = url
        response = None
        for _ in range(max_redirects + 1):
            response = self._get_with_retry(current, deadline, user_agent)
            location = response.headers.get("location")
            if response.status in REDIRECT_STATUSES and location:
                nxt = urllib.parse.urljoin(current, location)
                chain.append(current)
                if not self.policy.permits(nxt) or may_follow is None or not may_follow(nxt):
                    response.final_url = nxt
                    break
                current = nxt
                continue
            response.final_url = current
            break
        else:
            response.error = response.error or "more than %d redirects" % max_redirects
        response.url = url
        response.redirect_chain = chain
        return response

    def _get_with_retry(self, url, deadline, user_agent):
        response = self._get_once(url, deadline, user_agent)
        transient = response.status in TRANSIENT_STATUSES or (
            response.status is None and response.error and "budget" not in response.error)
        if transient and (deadline is None or time.monotonic() + RETRY_PAUSE_S < deadline):
            time.sleep(RETRY_PAUSE_S)
            response = self._get_once(url, deadline, user_agent)
        return response

    def _get_once(self, url, deadline, user_agent):
        response = Response(url)
        if not self.policy.permits(url):
            response.error = "destination blocked by network policy"
            return response
        netloc = urllib.parse.urlsplit(url).netloc.lower()
        with self._lock_for(netloc):
            delay = self._delays.get(netloc, 0.0)
            wait = self._last_request.get(netloc, 0.0) + delay - time.monotonic()
            if wait > 0:
                if deadline is not None and time.monotonic() + wait >= deadline:
                    response.error = "budget exhausted before the crawl-delay elapsed"
                    return response
                time.sleep(wait)
            timeout = self.timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.2:
                    response.error = "budget exhausted"
                    return response
                timeout = min(timeout, remaining)
            request = urllib.request.Request(url, method="GET", headers={
                "User-Agent": user_agent or self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
                "Accept-Encoding": "gzip",
            })
            response.fetched_at = utc_now()
            _TIMING.connect_ms = None
            started = time.monotonic()
            raw = None
            try:
                try:
                    handle = self._opener.open(request, timeout=timeout)
                except urllib.error.HTTPError as exc:
                    handle = exc
                response.ttfb_ms = round((time.monotonic() - started) * 1000, 1)
                response.connect_ms = _TIMING.connect_ms
                response.status = handle.getcode() if hasattr(handle, "getcode") else handle.code
                response.headers = {k.lower(): v for k, v in (handle.headers or {}).items()}
                with handle:
                    raw = handle.read(MAX_BODY_BYTES + 1)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                    http.client.HTTPException, ssl.SSLError, OSError, ValueError) as exc:
                response.error = "%s: %s" % (type(exc).__name__, getattr(exc, "reason", exc))
            finally:
                self._last_request[netloc] = time.monotonic()
            response.fetch_ms = round((time.monotonic() - started) * 1000, 1)
        if raw is not None:
            if len(raw) > MAX_BODY_BYTES:
                raw, response.truncated = raw[:MAX_BODY_BYTES], True
            encoding = response.headers.get("content-encoding", "").lower()
            if encoding in ("gzip", "deflate"):
                raw, decoded_truncated = inflate(raw, encoding)
                response.truncated = response.truncated or decoded_truncated
            response.body = raw
            response.content_type = response.headers.get("content-type")
            response.text = _decode(raw, response.content_type)
        return response
