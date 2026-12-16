"""SSRF guard (validation + socket-level DNS-rebinding protection) for user-supplied URLs."""

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpcore
import httpx

from app.core.config import Settings, get_settings
from app.core.exceptions import DomainValidationError
from app.core.security import decrypt_secret
from app.domain.model_dispatcher import VerifiedEndpoint
from app.models.enums import ProviderProtocol

if TYPE_CHECKING:
    from app.domain.catalog_scope import CatalogScope
    from app.models import AIProvider, AppSettings, ProviderApiKey

_BLOCKED_HOSTNAMES = frozenset({"localhost", "metadata.google.internal"})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal")
type _SocketOption = (
    tuple[int, int, int]
    | tuple[int, int, bytes | bytearray]
    | tuple[int, int, None, int]
)

ssrf_enforce_public_ctx: ContextVar[bool] = ContextVar("ssrf_enforce_public", default=False)


def _is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked(ip.ipv4_mapped)
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_blocked_hostname(host: str) -> bool:
    low = host.strip("[]").lower().rstrip(".")
    return low in _BLOCKED_HOSTNAMES or any(low.endswith(suffix) for suffix in _BLOCKED_SUFFIXES)


def resolve_public_ip(host: str, port: int) -> str:
    """Resolve host once and verify every returned IP is public; returns the pinned IP literal."""
    clean = host.strip("[]")
    if _is_blocked_hostname(clean):
        raise httpcore.ConnectError(f"Blocked non-public hostname: {clean}")
    try:
        literal = ipaddress.ip_address(clean)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked(literal):
            raise httpcore.ConnectError(f"Blocked non-public IP address: {clean}")
        return clean
    try:
        infos = socket.getaddrinfo(clean, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise httpcore.ConnectError(f"Unable to resolve host: {clean}") from exc
    resolved_ips: list[str] = []
    for info in infos:
        raw_addr = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_addr)
        except ValueError:
            continue
        if _is_blocked(addr):
            raise httpcore.ConnectError(f"Blocked non-public resolved IP for host: {clean}")
        resolved_ips.append(str(addr))
    if not resolved_ips:
        raise httpcore.ConnectError(f"Host resolved to no usable IP addresses: {clean}")
    return resolved_ips[0]


class SafeAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Pins TCP connects to validated public IPs when public egress enforcement is active."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - required httpcore backend signature
        local_address: str | None = None,
        socket_options: Iterable[_SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        target = await asyncio.to_thread(resolve_public_ip, host, port) if ssrf_enforce_public_ctx.get() else host
        return await self._inner.connect_tcp(
            target,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - required httpcore backend signature
        socket_options: Iterable[_SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if ssrf_enforce_public_ctx.get():
            raise httpcore.ConnectError("Unix domain sockets are blocked for public egress.")
        return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def install_ssrf_network_guard(transport: httpx.AsyncHTTPTransport) -> None:
    """Wrap the underlying httpcore pool network backend with SafeAsyncNetworkBackend."""
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return
    inner = getattr(pool, "_network_backend", None)
    if isinstance(inner, httpcore.AsyncNetworkBackend) and not isinstance(inner, SafeAsyncNetworkBackend):
        pool._network_backend = SafeAsyncNetworkBackend(inner)


@contextmanager
def enforce_public_egress(enabled: bool = True) -> Iterator[None]:
    """Enforce socket-level public IP pinning within the current async task context."""
    token = ssrf_enforce_public_ctx.set(enabled)
    try:
        yield
    finally:
        ssrf_enforce_public_ctx.reset(token)


async def assert_public_url(url: str, *, field: str = "URL", allow_private: bool = False) -> None:
    """Allow only http(s) URLs whose host does not resolve to a private / loopback / link-local address."""
    if not url:
        return
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise DomainValidationError(f"{field} must be a valid http(s) URL.")
    if parsed.username or parsed.password:
        raise DomainValidationError(f"{field} must not contain embedded credentials.")
    if allow_private:
        return
    host = parsed.hostname.strip("[]")
    if _is_blocked_hostname(host):
        raise DomainValidationError(f"{field} must not point to a private network address.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked(literal):
            raise DomainValidationError(f"{field} must not point to a private network address.")
        return
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except socket.gaierror:
        return  # unresolvable hosts are re-verified at connect time if enforcement is active
    for info in infos:
        raw_addr = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_addr)
        except ValueError:
            continue
        if _is_blocked(addr):
            raise DomainValidationError(f"{field} must not point to a private network address.")


class SafeMockTransport(httpx.AsyncBaseTransport):
    """Preserves socket-level public-IP pinning checks when tests inject httpx.MockTransport."""

    def __init__(
        self, inner: httpx.AsyncBaseTransport, *, resolver: Callable[[str, int], str] = resolve_public_ip
    ) -> None:
        self._inner = inner
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if ssrf_enforce_public_ctx.get():
            host = request.url.host or ""
            port = request.url.port or (443 if request.url.scheme == "https" else 80)
            try:
                await asyncio.to_thread(self._resolver, host, port)
            except httpcore.ConnectError as exc:
                raise httpx.ConnectError(str(exc), request=request) from exc
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def verify_and_mint_endpoint(
    scope: CatalogScope,
    provider: AIProvider,
    key: ProviderApiKey,
    cfg: AppSettings,
    settings: Settings | None = None,
) -> VerifiedEndpoint:
    """Validate BYOK URLs (when public egress is enforced) and mint a VerifiedEndpoint."""
    resolved = settings or get_settings()
    enforce = scope.enforces_ssrf and not resolved.allow_private_byok_urls
    if enforce:
        await assert_public_url(provider.base_url, field="Base URL", allow_private=False)
        await assert_public_url(provider.custom_proxy_url, field="Proxy URL", allow_private=False)
    proxy = ""
    if provider.protocol == ProviderProtocol.GEMINI_NATIVE and provider.use_proxy:
        proxy = (provider.custom_proxy_url or cfg.gemini_proxy_url or "").strip()
    return VerifiedEndpoint(
        protocol=provider.protocol,
        base_url=provider.base_url,
        api_key=decrypt_secret(key.encrypted_key, settings),
        proxy_url=proxy,
        timeout=float(cfg.api_timeout_seconds),
        enforce_public_ip=enforce,
    )
