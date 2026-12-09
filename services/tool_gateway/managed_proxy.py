"""Gateway-managed loopback HTTP/CONNECT proxy enforcing per-task domain allowlists.

Designed to pair with ``codex-linux-sandbox --managed-network "{}"``. The sandbox
helper runs the child inside an isolated network namespace (``--unshare-net``)
and bridges only the loopback proxy URL from the child namespace to this host
listener. Direct network access inside the sandbox remains blocked; every
egress request passes through this allowlist proxy.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import selectors
import socket
import threading
from typing import Callable, Sequence
from urllib.parse import urlsplit

DEFAULT_ALLOWED_PORTS = frozenset({80, 443})
MAX_HEADER_BYTES = 16 * 1024
MAX_CONCURRENT_CONNECTIONS = 32
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_IDLE_TIMEOUT = 30.0

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


class ProxyPolicyError(ValueError):
    """Raised when a domain allowlist or proxy configuration is invalid."""


@dataclass(frozen=True, slots=True)
class ProxyDecision:
    """Single egress decision recorded by the managed allowlist proxy."""

    method: str
    host: str
    port: int
    allowed: bool
    reason: str


def _is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def _validate_hostname_labels(hostname: str, *, min_labels: int = 2) -> str:
    if not hostname or len(hostname) > 253:
        raise ProxyPolicyError(f"Invalid domain length: {hostname!r}")
    if _is_ip_literal(hostname):
        raise ProxyPolicyError(f"IP literals are not permitted in domain allowlist: {hostname!r}")
    labels = hostname.split(".")
    if len(labels) < min_labels:
        raise ProxyPolicyError(f"Domain must have at least {min_labels} labels: {hostname!r}")
    if any(not _LABEL_RE.fullmatch(label) for label in labels):
        raise ProxyPolicyError(f"Invalid hostname label in domain: {hostname!r}")
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise ProxyPolicyError(f"Loopback domains are not permitted: {hostname!r}")
    return hostname


def validate_allowed_domains(domains: Sequence[str] | None) -> tuple[str, ...]:
    """Validate and normalize a per-task domain allowlist.

    Supports exact domains (``docs.python.org``) and subdomain wildcards
    (``*.python.org``, matching subdomains only, never bare TLDs).
    """
    if not domains:
        return ()
    if isinstance(domains, (str, bytes)):
        raise ProxyPolicyError("allowed_domains must be a sequence of domain strings")

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in domains:
        if not isinstance(raw, str):
            raise ProxyPolicyError("Each allowed domain must be a string")
        entry = raw.strip().lower().rstrip(".")
        if not entry or any(ch.isspace() for ch in entry) or "/" in entry or ":" in entry:
            raise ProxyPolicyError(f"Invalid domain entry: {raw!r}")
        if entry.startswith("*."):
            base = _validate_hostname_labels(entry[2:], min_labels=2)
            canonical = f"*.{base}"
        elif "*" in entry:
            raise ProxyPolicyError(f"Wildcard is only allowed as a leading '*.' prefix: {raw!r}")
        else:
            canonical = _validate_hostname_labels(entry, min_labels=2)
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    return tuple(normalized)


def domain_matches_allowlist(host: str, allowlist: Sequence[str]) -> bool:
    """Return True iff ``host`` matches at least one entry in ``allowlist``."""
    if not host or not allowlist:
        return False
    clean = host.strip().lower().rstrip(".")
    if not clean or _is_ip_literal(clean):
        return False
    for entry in allowlist:
        if entry.startswith("*."):
            suffix = entry[1:]  # ".example.com"
            if clean.endswith(suffix) and len(clean) > len(suffix):
                return True
        elif clean == entry:
            return True
    return False


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _read_http_head(conn: socket.socket, *, timeout: float) -> tuple[bytes, bytes]:
    """Read until ``\\r\\n\\r\\n`` with a strict size cap; return ``(head, remainder)``."""
    conn.settimeout(timeout)
    buf = bytearray()
    while True:
        marker = buf.find(b"\r\n\r\n")
        if marker != -1:
            return bytes(buf[:marker]), bytes(buf[marker + 4 :])
        if len(buf) >= MAX_HEADER_BYTES:
            raise ValueError("HTTP header exceeds limit")
        chunk = conn.recv(min(4096, MAX_HEADER_BYTES - len(buf)))
        if not chunk:
            raise EOFError("Connection closed before HTTP header completed")
        buf.extend(chunk)


def _send_error(conn: socket.socket, status: str, body: str = "") -> None:
    payload = body.encode("utf-8")
    response = (
        f"HTTP/1.1 {status}\r\n"
        f"Connection: close\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"\r\n"
    ).encode("ascii") + payload
    try:
        conn.sendall(response)
    except OSError:
        pass


def _relay_bidirectional(
    left: socket.socket,
    right: socket.socket,
    stop_event: threading.Event,
    *,
    idle_timeout: float,
) -> None:
    """Relay bytes in both directions until EOF, idle timeout, or shutdown."""
    left.setblocking(False)
    right.setblocking(False)
    peers = {left: right, right: left}
    open_readers = {left, right}

    with selectors.DefaultSelector() as selector:
        selector.register(left, selectors.EVENT_READ)
        selector.register(right, selectors.EVENT_READ)
        while open_readers and not stop_event.is_set():
            events = selector.select(timeout=min(0.5, idle_timeout))
            if not events:
                continue
            for key, _ in events:
                src = key.fileobj
                assert isinstance(src, socket.socket)
                dst = peers[src]
                try:
                    data = src.recv(16384)
                except BlockingIOError:
                    continue
                except OSError:
                    data = b""
                if not data:
                    try:
                        selector.unregister(src)
                    except KeyError:
                        pass
                    open_readers.discard(src)
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                try:
                    dst.setblocking(True)
                    dst.settimeout(idle_timeout)
                    dst.sendall(data)
                except OSError:
                    return
                finally:
                    try:
                        dst.setblocking(False)
                    except OSError:
                        pass


ResolverFn = Callable[[str, int], list[tuple[int, int, int, str, tuple]]]


def _default_resolver(host: str, port: int) -> list[tuple[int, int, int, str, tuple]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


class ManagedAllowlistProxy:
    """Ephemeral loopback HTTP/CONNECT proxy enforcing a strict domain allowlist."""

    def __init__(
        self,
        allowed_domains: Sequence[str] | None,
        *,
        allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        resolver: ResolverFn | None = None,
        allow_non_global_ips: bool = False,
    ) -> None:
        self.allowed_domains = validate_allowed_domains(allowed_domains)
        if not allowed_ports or any(not (1 <= p <= 65535) for p in allowed_ports):
            raise ProxyPolicyError("allowed_ports must contain valid TCP ports")
        self.allowed_ports = frozenset(allowed_ports)
        self.connect_timeout = float(connect_timeout)
        self.idle_timeout = float(idle_timeout)
        self._resolver = resolver or _default_resolver
        self._allow_non_global_ips = bool(allow_non_global_ips)

        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._decisions: list[ProxyDecision] = []
        self._conn_semaphore = threading.Semaphore(MAX_CONCURRENT_CONNECTIONS)
        self._active_sockets: set[socket.socket] = set()
        self._host = "127.0.0.1"
        self._port = 0

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        if self._port == 0:
            raise RuntimeError("ManagedAllowlistProxy is not started")
        return self._port

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> ManagedAllowlistProxy:
        if self._server_sock is not None:
            return self
        self._stop.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._host, 0))
        sock.listen(32)
        sock.settimeout(0.25)
        self._port = int(sock.getsockname()[1])
        self._server_sock = sock
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name=f"angela-proxy-{self._port}",
            daemon=True,
        )
        self._accept_thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        sock = self._server_sock
        self._server_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self._lock:
            active = list(self._active_sockets)
        for conn in active:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None

    def __enter__(self) -> ManagedAllowlistProxy:
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def decisions(self) -> tuple[ProxyDecision, ...]:
        with self._lock:
            return tuple(self._decisions)

    def summary(self) -> dict[str, object]:
        with self._lock:
            records = list(self._decisions)
        allowed_hits = sorted({d.host for d in records if d.allowed})
        denied_hits = sorted({d.host for d in records if not d.allowed})
        return {
            "allowed_count": sum(1 for d in records if d.allowed),
            "denied_count": sum(1 for d in records if not d.allowed),
            "allowed_domains_hit": allowed_hits,
            "denied_domains_hit": denied_hits,
        }

    def _record(self, method: str, host: str, port: int, allowed: bool, reason: str) -> None:
        with self._lock:
            self._decisions.append(ProxyDecision(method, host, port, allowed, reason))

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._server_sock
            if sock is None:
                return
            try:
                client, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._conn_semaphore.acquire(blocking=False):
                _send_error(client, "503 Service Unavailable", "Proxy connection limit reached")
                try:
                    client.close()
                except OSError:
                    pass
                continue
            worker = threading.Thread(
                target=self._handle_client_wrapper,
                args=(client,),
                daemon=True,
            )
            worker.start()

    def _handle_client_wrapper(self, client: socket.socket) -> None:
        with self._lock:
            self._active_sockets.add(client)
        try:
            self._handle_client(client)
        except Exception:
            pass
        finally:
            with self._lock:
                self._active_sockets.discard(client)
            try:
                client.close()
            except OSError:
                pass
            self._conn_semaphore.release()

    def _connect_upstream(self, host: str, port: int) -> socket.socket:
        infos = self._resolver(host, port)
        if not infos:
            raise OSError("DNS resolution returned no addresses")
        validated_targets: list[tuple[int, int, int, tuple]] = []
        for family, socktype, proto, _canon, sockaddr in infos:
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            ip_str = sockaddr[0]
            if not self._allow_non_global_ips and not _is_public_ip(ip_str):
                raise PermissionError(f"Target resolved to non-global IP: {ip_str}")
            validated_targets.append((family, socktype, proto, sockaddr))
        if not validated_targets:
            raise PermissionError("No permitted IP targets resolved")

        last_err: OSError | None = None
        for family, socktype, proto, sockaddr in validated_targets:
            upstream = socket.socket(family, socktype, proto)
            upstream.settimeout(self.connect_timeout)
            try:
                upstream.connect(sockaddr)
                return upstream
            except OSError as exc:
                last_err = exc
                try:
                    upstream.close()
                except OSError:
                    pass
        raise last_err or OSError("Failed to connect upstream")

    def _authorize(self, method: str, host: str, port: int) -> tuple[bool, str]:
        if port not in self.allowed_ports:
            return False, f"port {port} is not allowed"
        if not domain_matches_allowlist(host, self.allowed_domains):
            return False, "domain not in task allowlist"
        return True, "allowlist"

    def _handle_client(self, client: socket.socket) -> None:
        try:
            head_bytes, remainder = _read_http_head(client, timeout=self.connect_timeout)
        except (OSError, EOFError, ValueError):
            _send_error(client, "400 Bad Request", "Invalid proxy request")
            return

        try:
            head_text = head_bytes.decode("iso-8859-1")
        except UnicodeDecodeError:
            _send_error(client, "400 Bad Request", "Malformed request header")
            return

        lines = head_text.split("\r\n")
        if not lines:
            _send_error(client, "400 Bad Request", "Empty request")
            return

        parts = lines[0].split(" ")
        if len(parts) != 3:
            _send_error(client, "400 Bad Request", "Malformed request line")
            return
        method, target, version = parts
        if not version.startswith("HTTP/1."):
            _send_error(client, "505 HTTP Version Not Supported")
            return

        if method == "CONNECT":
            self._handle_connect(client, target)
            return

        if method in _HTTP_METHODS:
            self._handle_http_forward(client, method, target, version, lines[1:], remainder)
            return

        _send_error(client, "405 Method Not Allowed")

    def _handle_connect(self, client: socket.socket, target: str) -> None:
        if ":" not in target or target.startswith("["):
            _send_error(client, "400 Bad Request", "CONNECT requires host:port")
            return
        host, port_str = target.rsplit(":", 1)
        host = host.strip().lower().rstrip(".")
        try:
            port = int(port_str)
        except ValueError:
            _send_error(client, "400 Bad Request", "Invalid CONNECT port")
            return

        ok, reason = self._authorize("CONNECT", host, port)
        if not ok:
            self._record("CONNECT", host, port, False, reason)
            _send_error(client, "403 Forbidden", f"Blocked by Gateway proxy: {reason}")
            return

        try:
            upstream = self._connect_upstream(host, port)
        except PermissionError as exc:
            self._record("CONNECT", host, port, False, str(exc))
            _send_error(client, "403 Forbidden", f"Blocked by Gateway proxy: {exc}")
            return
        except OSError as exc:
            self._record("CONNECT", host, port, False, f"upstream_error: {exc}")
            _send_error(client, "502 Bad Gateway", "Upstream connection failed")
            return

        self._record("CONNECT", host, port, True, reason)
        with self._lock:
            self._active_sockets.add(upstream)
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _relay_bidirectional(client, upstream, self._stop, idle_timeout=self.idle_timeout)
        finally:
            with self._lock:
                self._active_sockets.discard(upstream)
            try:
                upstream.close()
            except OSError:
                pass

    def _handle_http_forward(
        self,
        client: socket.socket,
        method: str,
        target: str,
        version: str,
        header_lines: list[str],
        remainder: bytes,
    ) -> None:
        parsed = urlsplit(target)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            _send_error(client, "400 Bad Request", "Absolute http:// URI required")
            return
        host = parsed.hostname.strip().lower().rstrip(".")
        port = parsed.port or 80

        ok, reason = self._authorize(method, host, port)
        if not ok:
            self._record(method, host, port, False, reason)
            _send_error(client, "403 Forbidden", f"Blocked by Gateway proxy: {reason}")
            return

        try:
            upstream = self._connect_upstream(host, port)
        except PermissionError as exc:
            self._record(method, host, port, False, str(exc))
            _send_error(client, "403 Forbidden", f"Blocked by Gateway proxy: {exc}")
            return
        except OSError as exc:
            self._record(method, host, port, False, f"upstream_error: {exc}")
            _send_error(client, "502 Bad Gateway", "Upstream connection failed")
            return

        self._record(method, host, port, True, reason)
        origin_path = parsed.path or "/"
        if parsed.query:
            origin_path = f"{origin_path}?{parsed.query}"

        filtered_headers: list[str] = []
        has_host = False
        for line in header_lines:
            if not line or ":" not in line:
                continue
            name, _ = line.split(":", 1)
            lower = name.strip().lower()
            if lower in {"proxy-connection", "proxy-authorization", "connection"}:
                continue
            if lower == "host":
                has_host = True
            filtered_headers.append(line)
        if not has_host:
            host_header = host if port == 80 else f"{host}:{port}"
            filtered_headers.append(f"Host: {host_header}")
        filtered_headers.append("Connection: close")

        outbound_head = (
            f"{method} {origin_path} {version}\r\n"
            + "\r\n".join(filtered_headers)
            + "\r\n\r\n"
        ).encode("iso-8859-1")

        with self._lock:
            self._active_sockets.add(upstream)
        try:
            upstream.sendall(outbound_head)
            if remainder:
                upstream.sendall(remainder)
            _relay_bidirectional(client, upstream, self._stop, idle_timeout=self.idle_timeout)
        finally:
            with self._lock:
                self._active_sockets.discard(upstream)
            try:
                upstream.close()
            except OSError:
                pass
