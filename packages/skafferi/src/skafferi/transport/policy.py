# SPDX-License-Identifier: Apache-2.0

"""Transport policy, SSRF IP validation, canonical URL normalization, and allow/denylist checks."""

import ipaddress
import math
import posixpath
import re
import socket
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from skafferi.transport.errors import (
    ForbiddenHostError,
    ForbiddenPathError,
    TransportNetworkError,
)

HttpMethod = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "REPORT"]
BudgetLane = Literal["interactive", "background"]
DnsResolver = Callable[[str, int], Sequence[str]]

ABSOLUTE_MAX_PER_MINUTE: Final[int] = 60
ABSOLUTE_MAX_PER_HOUR: Final[int] = 600
ABSOLUTE_MAX_PER_DAY: Final[int] = 3000

MIN_TIMEOUT_SECONDS: Final[float] = 1.0
MAX_TIMEOUT_SECONDS: Final[float] = 60.0

_ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "REPORT"}
)
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "::1", "localhost"})
_CGNAT_NETWORK: Final = ipaddress.IPv4Network("100.64.0.0/10")
_MAX_DECODE_ITERATIONS: Final[int] = 3

_MALFORMED_PERCENT_RE: Final = re.compile(r"%(?![0-9A-Fa-f]{2})")
_MULTI_SLASH_RE: Final = re.compile(r"/+")

GLOBAL_FORBIDDEN_PATH_PATTERNS: Final[tuple[str, ...]] = (
    r"(^|/)checkout(/|$)",
    r"(^|/)check-out(/|$)",
    r"(^|/)place[-_]?order(/|$)",
    r"(^|/)submit[-_]?order(/|$)",
    r"(^|/)confirm[-_]?order(/|$)",
    r"(^|/)payment(s|[-_]?method(s)?)?(/|$)",
    r"(^|/)pay(/|$)",
    r"(^|/)billing(/|$)",
    r"(^|/)vipps(/|$)",
    r"(^|/)klarna(/|$)",
    r"(^|/)stripe(/|$)",
    r"(^|/)adyen(/|$)",
    r"(^|/)nets(/|$)",
    r"(^|/)3ds(ecure)?(/|$)",
)

_ACTION_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "action",
        "step",
        "mode",
        "op",
        "operation",
        "cmd",
        "command",
        "intent",
        "flow",
        "stage",
        "method",
    }
)

_FORBIDDEN_QUERY_TOKEN_RE: Final = re.compile(
    r"(^|[^a-z0-9])("
    r"checkout|check-out|place[-_]?order|submit[-_]?order|confirm[-_]?order|"
    r"payment(s|[-_]?method(s)?)?|pay|billing|vipps|klarna|stripe|adyen|nets|3ds(ecure)?"
    r")($|[^a-z0-9])"
)


@dataclass(frozen=True, slots=True)
class BudgetQuota:
    per_minute: int
    per_hour: int
    per_day: int
    min_spacing_ms: int = 0
    background_reserve_share: float = 0.15

    def __post_init__(self) -> None:
        if self.per_minute < 1:
            raise ValueError(f"per_minute must be >= 1, got {self.per_minute}")
        if self.per_hour < 1:
            raise ValueError(f"per_hour must be >= 1, got {self.per_hour}")
        if self.per_day < 1:
            raise ValueError(f"per_day must be >= 1, got {self.per_day}")
        if self.min_spacing_ms < 0:
            raise ValueError(f"min_spacing_ms must be >= 0, got {self.min_spacing_ms}")
        if not math.isfinite(self.background_reserve_share) or not (
            0.0 <= self.background_reserve_share <= 0.9
        ):
            raise ValueError(
                "background_reserve_share must be finite and in [0.0, 0.9], "
                f"got {self.background_reserve_share!r}"
            )
        object.__setattr__(self, "per_minute", min(self.per_minute, ABSOLUTE_MAX_PER_MINUTE))
        object.__setattr__(self, "per_hour", min(self.per_hour, ABSOLUTE_MAX_PER_HOUR))
        object.__setattr__(self, "per_day", min(self.per_day, ABSOLUTE_MAX_PER_DAY))


@dataclass(frozen=True, slots=True)
class TransportPolicy:
    budget_key: str
    allowed_hosts: frozenset[str]
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset()
    allowed_mutations: tuple[tuple[str, str, str], ...] = ()
    allowed_read_paths: tuple[str, ...] = ()
    allow_loopback_http: bool = False
    allow_private_ips: bool = False
    forbidden_paths: tuple[str, ...] = ()
    quota: BudgetQuota = field(default_factory=lambda: BudgetQuota(30, 300, 1500))
    timeout_seconds: float = 30.0
    max_response_bytes: int = 10 * 1024 * 1024
    max_get_redirects: int = 5
    honor_etag: bool = True
    use_cookies: bool = False
    cookie_hosts: frozenset[str] = frozenset()
    contact: str = ""
    allow_unauthorized_retry: bool = False

    def __post_init__(self) -> None:
        if not self.budget_key or self.budget_key != self.budget_key.strip():
            raise ValueError(f"Invalid budget_key: {self.budget_key!r}")
        if not math.isfinite(self.timeout_seconds):
            raise ValueError(f"timeout_seconds must be finite, got {self.timeout_seconds!r}")
        clamped_timeout = max(MIN_TIMEOUT_SECONDS, min(self.timeout_seconds, MAX_TIMEOUT_SECONDS))
        object.__setattr__(self, "timeout_seconds", clamped_timeout)
        if self.max_response_bytes < 1:
            raise ValueError(f"max_response_bytes must be >= 1, got {self.max_response_bytes}")
        if self.max_get_redirects < 0:
            raise ValueError(f"max_get_redirects must be >= 0, got {self.max_get_redirects}")
        object.__setattr__(
            self,
            "allowed_hosts",
            frozenset(host.lower() for host in self.allowed_hosts),
        )
        object.__setattr__(
            self,
            "cookie_hosts",
            frozenset(host.lower() for host in self.cookie_hosts),
        )
        for _scheme, _host, port in self.allowed_origins:
            if not (1 <= port <= 65535):
                raise ValueError(f"allowed_origins port must be in 1..65535, got {port}")
        object.__setattr__(
            self,
            "allowed_origins",
            frozenset(
                (scheme.lower(), host.lower(), port) for scheme, host, port in self.allowed_origins
            ),
        )


@dataclass(frozen=True, slots=True)
class NormalizedRequestTarget:
    url: str
    scheme: str
    host: str
    port: int
    origin: str
    origin_tuple: tuple[str, str, int]
    normalized_path: str
    query: str
    wire_path: str = "/"
    resolved_ips: tuple[str, ...] = ()


def default_dns_resolver(host: str, port: int) -> tuple[str, ...]:
    """Resolve host via system DNS into unique IP address strings."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if ip_str not in seen:
            seen.append(ip_str)
    return tuple(seen)


def _is_public_ipv4(addr: ipaddress.IPv4Address) -> bool:
    if addr in _CGNAT_NETWORK:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return bool(addr.is_global)


def is_public_ip(ip_str: str) -> bool:
    """Return True iff ip_str is a globally routable public IPv4/IPv6 address."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_public_ipv4(addr.ipv4_mapped)
        if addr.sixtofour is not None and not _is_public_ipv4(addr.sixtofour):
            return False
        if addr.teredo is not None and (
            not _is_public_ipv4(addr.teredo[0]) or not _is_public_ipv4(addr.teredo[1])
        ):
            return False
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or addr.is_site_local
        ):
            return False
        return bool(addr.is_global)

    return _is_public_ipv4(addr)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _decode_iteratively(
    raw: str,
    *,
    budget_key: str,
    reject_semicolon: bool,
    context: str = "path",
) -> str:
    current = raw
    for _ in range(_MAX_DECODE_ITERATIONS):
        if _MALFORMED_PERCENT_RE.search(current) is not None:
            raise ForbiddenPathError(budget_key, f"<{context}>", "malformed percent-encoding")
        if reject_semicolon and ";" in current:
            raise ForbiddenPathError(
                budget_key, f"<{context}>", "semicolon path parameter forbidden"
            )
        decoded = urllib.parse.unquote(current)
        if "\x00" in decoded or "\r" in decoded or "\n" in decoded or _has_control_chars(decoded):
            raise ForbiddenPathError(
                budget_key, f"<{context}>", "control character after percent-decoding"
            )
        if reject_semicolon and ";" in decoded:
            raise ForbiddenPathError(
                budget_key, f"<{context}>", "encoded semicolon path parameter forbidden"
            )
        if decoded == current:
            return decoded
        current = decoded

    if _MALFORMED_PERCENT_RE.search(current) is not None:
        raise ForbiddenPathError(budget_key, f"<{context}>", "malformed percent-encoding")
    if urllib.parse.unquote(current) != current:
        raise ForbiddenPathError(budget_key, f"<{context}>", "excessive nested percent-encoding")
    return current


def _inspect_query_tokens(raw_query: str, *, budget_key: str) -> None:
    if not raw_query:
        return
    if _has_control_chars(raw_query):
        raise ForbiddenPathError(budget_key, "<query>", "control character in query")

    # Inspect raw segments split on both '&' and ';' as well as parsed key=value pairs.
    for segment in re.split(r"[&;]", raw_query):
        if not segment:
            continue
        if "=" in segment:
            raw_key, raw_val = segment.split("=", 1)
        else:
            raw_key, raw_val = segment, ""
        key_decoded = _decode_iteratively(
            raw_key.replace("+", " "),
            budget_key=budget_key,
            reject_semicolon=False,
            context="query",
        ).casefold()
        val_decoded = _decode_iteratively(
            raw_val.replace("+", " "),
            budget_key=budget_key,
            reject_semicolon=False,
            context="query",
        ).casefold()

        if _FORBIDDEN_QUERY_TOKEN_RE.search(key_decoded) is not None:
            raise ForbiddenPathError(
                budget_key,
                "<query>",
                "forbidden query parameter key",
            )
        if (
            key_decoded in _ACTION_QUERY_KEYS
            and _FORBIDDEN_QUERY_TOKEN_RE.search(val_decoded) is not None
        ):
            raise ForbiddenPathError(
                budget_key,
                "<query>",
                f"forbidden query action parameter {key_decoded!r}",
            )


def _format_host_for_url(host: str) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _validate_host_ips(
    host: str,
    port: int,
    policy: TransportPolicy,
    dns_resolver: DnsResolver | None,
) -> tuple[str, ...]:
    is_loopback_target = policy.allow_loopback_http and host in _LOOPBACK_HOSTS
    if policy.allow_private_ips or is_loopback_target:
        return ()

    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not is_public_ip(host):
            raise ForbiddenHostError(host, "non-public IP literal forbidden")
        return (host,)

    resolver = dns_resolver if dns_resolver is not None else default_dns_resolver
    try:
        resolved_ips = tuple(resolver(host, port))
    except OSError as exc:
        raise TransportNetworkError(
            policy.budget_key, f"DNS resolution failed for {host!r}"
        ) from exc

    if not resolved_ips:
        raise TransportNetworkError(
            policy.budget_key, f"DNS resolution returned no addresses for {host!r}"
        )

    for ip_str in resolved_ips:
        if not is_public_ip(ip_str):
            raise ForbiddenHostError(host, f"resolved to non-public IP {ip_str!r}")
    return resolved_ips


def normalize_url(
    url: str,
    policy: TransportPolicy,
    *,
    dns_resolver: DnsResolver | None = None,
) -> NormalizedRequestTarget:
    """Validate and canonically normalize an outbound URL against TransportPolicy."""
    if not url or _has_control_chars(url):
        raise ForbiddenPathError(policy.budget_key, "<url>", "empty URL or control character")

    parsed = urllib.parse.urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        raise ForbiddenHostError(parsed.hostname or "", "userinfo forbidden in URL")

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ForbiddenHostError("", "missing hostname")

    if scheme == "https":
        default_port = 443
    elif scheme == "http":
        if not (policy.allow_loopback_http and host in _LOOPBACK_HOSTS):
            raise ForbiddenHostError(host, "plain HTTP allowed only for loopback when enabled")
        default_port = 80
    else:
        raise ForbiddenHostError(host, f"unsupported scheme {scheme!r}")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise ForbiddenHostError(host, "invalid port") from exc
    port = default_port if explicit_port is None else explicit_port
    if not (1 <= port <= 65535):
        raise ForbiddenHostError(host, f"port {port} out of valid range 1..65535")

    if host not in policy.allowed_hosts:
        raise ForbiddenHostError(host, "host not in allowed_hosts")

    origin_tuple = (scheme, host, port)
    if policy.allowed_origins and origin_tuple not in policy.allowed_origins:
        raise ForbiddenHostError(host, f"origin {origin_tuple!r} not in allowed_origins")

    resolved_ips = _validate_host_ips(host, port, policy, dns_resolver)

    raw_path = parsed.path or "/"
    if ";" in raw_path:
        raise ForbiddenPathError(policy.budget_key, "<path>", "semicolon path parameter forbidden")

    decoded_path = _decode_iteratively(
        raw_path, budget_key=policy.budget_key, reject_semicolon=True, context="path"
    )
    folded = _MULTI_SLASH_RE.sub("/", decoded_path.replace("\\", "/"))
    had_trailing_slash = len(folded) > 1 and folded.endswith("/")
    if not folded.startswith("/"):
        folded = "/" + folded

    normed = posixpath.normpath(folded)
    if normed.startswith("//"):
        normed = "/" + normed.lstrip("/")

    if len(normed) > 1 and normed.endswith("/"):
        normed = normed.rstrip("/")

    normalized_path = normed.casefold()

    _inspect_query_tokens(parsed.query, budget_key=policy.budget_key)

    wire_path = f"{normed}/" if had_trailing_slash and normed != "/" else normed
    encoded_path = urllib.parse.quote(wire_path, safe="/:@!$&'()*+,=-._~")

    formatted_host = _format_host_for_url(host)
    origin = f"{scheme}://{formatted_host}:{port}"
    netloc = formatted_host if port == default_port else f"{formatted_host}:{port}"
    canonical_url = urllib.parse.urlunsplit((scheme, netloc, encoded_path, parsed.query, ""))

    return NormalizedRequestTarget(
        url=canonical_url,
        scheme=scheme,
        host=host,
        port=port,
        origin=origin,
        origin_tuple=origin_tuple,
        normalized_path=normalized_path,
        query=parsed.query,
        wire_path=wire_path,
        resolved_ips=resolved_ips,
    )


def check_request_allowed(
    method: HttpMethod,
    url: str,
    policy: TransportPolicy,
    *,
    dns_resolver: DnsResolver | None = None,
) -> NormalizedRequestTarget:
    """Enforce URL normalization, allowlist-first mutation check, and denylist defense-in-depth."""
    upper_method = method.upper()
    if upper_method not in _ALLOWED_METHODS:
        raise ForbiddenPathError(
            policy.budget_key, "<method>", f"disallowed HTTP method {method!r}"
        )

    target = normalize_url(url, policy, dns_resolver=dns_resolver)

    if upper_method in ("GET", "HEAD") and policy.allowed_read_paths:
        read_path = target.wire_path.rstrip("/") or "/"
        matched_read = any(
            re.fullmatch(path_pattern, read_path) is not None
            for path_pattern in policy.allowed_read_paths
        )
        if not matched_read:
            raise ForbiddenPathError(
                policy.budget_key,
                f"{target.origin}<path>",
                f"{upper_method} path not in allowed_read_paths",
            )

    if upper_method not in ("GET", "HEAD"):
        mutation_path = target.wire_path.rstrip("/") or "/"
        matched_mutation = any(
            allowed_method.upper() == upper_method
            and allowed_origin.lower() == target.origin
            and re.fullmatch(path_pattern, mutation_path) is not None
            for allowed_method, allowed_origin, path_pattern in policy.allowed_mutations
        )
        if not matched_mutation:
            raise ForbiddenPathError(
                policy.budget_key,
                f"{target.origin}<path>",
                f"{upper_method} mutation not in allowed_mutations",
            )

    for pattern in (*GLOBAL_FORBIDDEN_PATH_PATTERNS, *policy.forbidden_paths):
        if re.search(pattern, target.normalized_path) is not None:
            raise ForbiddenPathError(
                policy.budget_key,
                f"{target.origin}<path>",
                f"matched forbidden path pattern {pattern!r}",
            )

    return target
