"""Making Python's TLS find the operating system's certificates."""

import os
import ssl

# Where Linux distributions keep their CA bundle.
_SYSTEM_CA_BUNDLES = [
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch, NixOS
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
]


def use_system_ca_bundle() -> None:
    """
    Point Python at the system's CA bundle when its own default doesn't exist.

    Standalone Python builds (such as the ones uv installs) look for
    /etc/ssl/cert.pem, which some systems (NixOS among them) don't have, and
    every HTTPS request then fails certificate verification. An explicit
    SSL_CERT_FILE is left alone.
    """
    if os.environ.get("SSL_CERT_FILE"):
        return
    default = ssl.get_default_verify_paths().openssl_cafile
    if default and os.path.exists(default):
        return
    for bundle in _SYSTEM_CA_BUNDLES:
        if os.path.exists(bundle):
            os.environ["SSL_CERT_FILE"] = bundle
            return
