"""Outbound URL policy for AI providers.

Rules: https only (unless explicitly allowed), no userinfo, no fragments, every
resolved address must be public, no redirects, bounded timeouts and response
size.  The guard is applied both when a provider is saved and before each call
so DNS rebinding cannot silently move a stored host onto a private address.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from . import config

BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "ip6-localhost", "metadata",
    "metadata.google.internal", "metadata.google.com",
}
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan")


class UnsafeURLError(ValueError):
    pass


def _is_public_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return False
    if ip.is_reserved or ip.is_unspecified:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_public_ip(str(ip.ipv4_mapped))
    return True


def validate_base_url(raw: str) -> str:
    """Validate and normalise a provider base URL, returning the cleaned value."""
    if not raw or not isinstance(raw, str):
        raise UnsafeURLError("base_url 不能为空")
    value = raw.strip()
    if len(value) > 500:
        raise UnsafeURLError("base_url 过长")
    if any(ch in value for ch in " \t\r\n"):
        raise UnsafeURLError("base_url 不得包含空白字符")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("base_url 必须是 http(s) URL")
    if parts.scheme == "http" and not config.ALLOW_INSECURE_HTTP:
        raise UnsafeURLError("出于安全考虑只允许 https（如需调试请显式设置 CHARTAUDIT_ALLOW_INSECURE_HTTP=1）")
    if parts.username or parts.password:
        raise UnsafeURLError("base_url 不得包含用户凭证")
    if parts.query or parts.fragment:
        raise UnsafeURLError("base_url 不得包含查询串或片段")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise UnsafeURLError("base_url 缺少主机名")
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES):
        raise UnsafeURLError("base_url 指向本地或内部主机")
    if host.rstrip(".").endswith("."):
        raise UnsafeURLError("base_url 主机名不合法")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not config.ALLOW_LOOPBACK_AI and not _is_public_ip(host):
            raise UnsafeURLError("base_url 指向非公网地址")
    else:
        try:
            infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise UnsafeURLError(f"base_url 主机名无法解析: {exc}") from exc
        addresses = {info[4][0] for info in infos}
        if not addresses:
            raise UnsafeURLError("base_url 主机名无法解析")
        for addr in addresses:
            if not config.ALLOW_LOOPBACK_AI and not _is_public_ip(addr):
                raise UnsafeURLError("base_url 解析到非公网地址")
    path = parts.path.rstrip("/")
    netloc = parts.netloc
    return f"{parts.scheme}://{netloc}{path}"


def validate_request_url(url: str) -> str:
    """Same policy applied to the fully built endpoint URL."""
    return validate_base_url(url)
