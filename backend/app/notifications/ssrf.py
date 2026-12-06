"""SSRF Validator, DNS IP Pinning & Slack Allow-List (Target: 100% Line + Branch Coverage)."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import socket
from typing import Callable, List, Optional, Set
from urllib.parse import urlsplit

SLACK_ALLOWED_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})


class SSRFError(ValueError):
    """Raised when an outbound URL violates scheme, allow-list, or SSRF IP constraints."""


@dataclass(frozen=True)
class PinnedTarget:
    """Validated outbound HTTP target pinned to a single verified global IP."""
    original_url: str
    scheme: str
    hostname: str
    port: int
    path_and_query: str
    pinned_ip: str
    pinned_url: str


def _is_ip_blocked(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if getattr(addr, "ipv4_mapped", None) is not None:
        return _is_ip_blocked(str(addr.ipv4_mapped))
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    )


def validate_and_pin_url(
    url: str,
    *,
    channel_type: str = "WEBHOOK",
    environment: str = "production",
    allow_test_http: bool = False,
    allowed_test_hosts: Optional[Set[str]] = None,
    resolver: Callable[..., List] = socket.getaddrinfo,
) -> PinnedTarget:
    """Validate scheme, Slack host allow-list, and DNS resolution, returning a pinned IP target."""
    parsed = urlsplit(str(url or "").strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    env_norm = str(environment or "production").lower().strip()
    is_prod = env_norm == "production"
    ch_norm = str(channel_type or "WEBHOOK").upper().strip()
    test_hosts = {h.lower() for h in (allowed_test_hosts or set())}

    if parsed.username or parsed.password:
        raise SSRFError("Credentials embedded in webhook URL are forbidden")
    if not hostname:
        raise SSRFError("Webhook URL must include a hostname")

    if scheme == "https":
        default_port = 443
    elif scheme == "http" and not is_prod and allow_test_http:
        default_port = 80
    else:
        raise SSRFError(f"Disallowed URL scheme '{scheme}' under ENVIRONMENT='{env_norm}'")

    port = parsed.port or default_port

    if ch_norm == "SLACK":
        if hostname not in SLACK_ALLOWED_HOSTS and not (not is_prod and hostname in test_hosts):
            raise SSRFError(f"Slack host '{hostname}' is not in SLACK_ALLOWED_HOSTS")

    try:
        addr_info = resolver(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFError(f"DNS resolution failed for '{hostname}': {exc}") from exc

    resolved_ips: List[str] = [str(item[4][0]) for item in addr_info if item[4]]
    if not resolved_ips:
        raise SSRFError(f"No IP addresses resolved for '{hostname}'")

    bypass_ip_block = (not is_prod) and (hostname in test_hosts)
    if not bypass_ip_block:
        for ip in resolved_ips:
            if _is_ip_blocked(ip):
                raise SSRFError(f"Resolved IP '{ip}' for '{hostname}' is blocked by SSRF policy")

    pinned_ip = resolved_ips[0]
    host_for_url = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    path_and_query = parsed.path or "/"
    if parsed.query:
        path_and_query = f"{path_and_query}?{parsed.query}"
    pinned_url = f"{scheme}://{host_for_url}:{port}{path_and_query}"

    return PinnedTarget(
        original_url=url,
        scheme=scheme,
        hostname=hostname,
        port=port,
        path_and_query=path_and_query,
        pinned_ip=pinned_ip,
        pinned_url=pinned_url,
    )
