"""Resolve the public host and port from FQDN, platform variables, or bind address."""

import ipaddress
import os

from Thunder.utils.config_values import CORRECTIONS, normalise_host, strip_matching_quotes

# Ordered: first set name wins. Each platform injects one with its host.
PLATFORM_HOST_VARIABLES = (
    "KOYEB_PUBLIC_DOMAIN",
    "RENDER_EXTERNAL_URL",
    "RAILWAY_PUBLIC_DOMAIN",
    "HEROKU_APP_NAME",
    "FLY_APP_NAME",
    "WEBSITE_HOSTNAME",  # Azure App Service
)

HEROKU_SUFFIX = ".herokuapp.com"
FLY_SUFFIX = ".fly.dev"


def platform_host_source(environ=None) -> tuple[str | None, str | None]:
    """Return the selected platform variable name and its host value."""
    env = os.environ if environ is None else environ
    for name in PLATFORM_HOST_VARIABLES:
        value = strip_matching_quotes(env.get(name) or "")
        if not value:
            continue
        if name == "HEROKU_APP_NAME":
            trimmed = value.rstrip("/.")
            return name, value if trimmed.lower().endswith(HEROKU_SUFFIX) else f"{value}{HEROKU_SUFFIX}"
        if name == "FLY_APP_NAME":
            trimmed = value.rstrip("/.")
            return name, value if trimmed.lower().endswith(FLY_SUFFIX) else f"{value}{FLY_SUFFIX}"
        return name, value
    return None, None


def platform_host(environ=None) -> str | None:
    """Return the platform host or URL for normalization."""
    return platform_host_source(environ)[1]


def resolve_public_host_source(
    configured: str,
    configured_port: int | None,
    bind_address: str,
    environ=None,
) -> tuple[str, int | None, str | None, str | None, bool]:
    """Resolve host, port, and platform source metadata."""
    if configured and not is_bind_address(configured):
        return configured, configured_port, None, None, False

    platform_name, detected = platform_host_source(environ)
    if detected:
        host, port, notes = normalise_host(detected)
        if host:
            if notes:
                CORRECTIONS.append("platform host")
            return host, port, platform_name, detected, True

    # Nothing usable: keep the configured value so the warning can quote it and
    # the startup checks can report it.
    return configured or bind_address, configured_port, platform_name, detected, False


def resolve_public_host(configured: str, configured_port: int | None,
                        bind_address: str, environ=None) -> tuple[str, int | None]:
    """Resolve host and port together; discard ports from overridden bind addresses."""
    host, port, _name, _raw, _used = resolve_public_host_source(
        configured, configured_port, bind_address, environ
    )
    return host, port


def resolve_host(configured: str, bind_address: str, environ=None) -> str:
    return resolve_public_host(configured, None, bind_address, environ)[0]


def is_bind_address(host: str) -> bool:
    normalized = host.strip().lower().removesuffix(".")
    if not normalized:
        return False
    if normalized == "localhost":
        return True
    candidate = normalized[1:-1] if normalized.startswith("[") and normalized.endswith("]") else normalized
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback or address.is_unspecified


def describe_missing_host(host: str) -> str:
    if is_bind_address(host):
        return (
            f"FQDN is unset or is a bind address ({host}); links would point at this "
            "machine. Set it to the public address, e.g. bot.example.com"
        )
    return ""


def describe_ignored_port(fqdn_port: int | None, port: int, no_port: bool) -> str:
    if fqdn_port is None or fqdn_port == port:
        return ""
    if no_port:
        return (f"FQDN port {fqdn_port} overrides PORT {port}; valid behind a proxy. "
                "Remove it from FQDN to omit the port.")
    return (f"FQDN port {fqdn_port} overrides PORT {port}; verify it is the public port.")
