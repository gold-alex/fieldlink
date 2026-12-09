#!/usr/bin/env python3
"""Fetch the two CA files the ESP32 firmware trusts for an ingest host.

    scripts/esp32-ca.py                      # host taken from device/esp32/config.json
    scripts/esp32-ca.py ingest.example.com   # or named

Writes, next to the firmware:

    device/esp32/ca-issuer.pem   the intermediate that issued the host's certificate  -> "ca_file"
    device/esp32/ca.pem          the root this computer's trust store ended the chain at -> "ca_fallback"

Why two. The board has a few kB of memory to spare during a TLS handshake, and checking a chain
all the way up to a 4096-bit root costs two more RSA-4096 signature checks than stopping at the
issuing intermediate. The intermediate is the cheap anchor; the CA replaces intermediates when it
likes, so the root is the durable one, and the firmware falls back to it by itself.

Nothing here is trusted because the server sent it: the connection is verified against this
computer's own trust store first (hostname included), and both files are taken from the chain
that verification built. If verification fails, nothing is written.

Needs Python 3.11+, like the rest of the kit (3.13+ uses the public API for the verified chain). No third-party packages.
"""

import json
import os
import socket
import ssl
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ESP32 = os.path.join(ROOT, "device", "esp32")


def fail(message):
    print("ca: FAIL: " + message, file=sys.stderr)
    sys.exit(1)


def host_from_config():
    path = os.path.join(ESP32, "config.json")
    try:
        with open(path) as f:
            url = json.load(f).get("ingest_url", "")
    except (OSError, ValueError):
        fail("no host given and device/esp32/config.json is missing or unreadable")
    if not url.startswith("https://"):
        fail("no host given and ingest_url in config.json is not an https:// URL")
    return url[len("https://") :].split("/", 1)[0]


def verified_chain(host, port):
    """DER certificates, leaf first, trust anchor last, as verified by the local trust store."""
    ctx = ssl.create_default_context()  # CERT_REQUIRED, hostname checked
    try:
        with (
            socket.create_connection((host, port), timeout=15) as raw,
            ctx.wrap_socket(raw, server_hostname=host) as tls,
        ):
            if hasattr(tls, "get_verified_chain"):  # Python 3.13+
                chain = tls.get_verified_chain()
            else:
                getter = getattr(tls._sslobj, "get_verified_chain", None)  # 3.10 to 3.12
                if getter is None:
                    fail("this Python cannot report the verified chain; use Python 3.10 or newer")
                chain = getter()
    except ssl.SSLCertVerificationError as e:
        fail(
            f"this computer's trust store does not verify {host}: {e.verify_message}. "
            "(python.org builds on macOS: run 'Install Certificates.command' once.) Nothing written."
        )
    except OSError as e:
        fail(f"could not connect to {host}:{port}: {e}")
    out = []
    for c in chain:
        out.append(c if isinstance(c, bytes) else c.public_bytes(ssl._ssl.ENCODING_DER))
    return out


def describe(pem):
    """Subject common name and expiry, for the operator. Best effort: display only."""
    path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
            f.write(pem)
            path = f.name
        info = ssl._ssl._test_decode_cert(path)
        names = dict(pair for rdn in info.get("subject", ()) for pair in rdn)
        return "{}, expires {}".format(names.get("commonName", "?"), info.get("notAfter", "?"))
    except Exception:
        return "(could not decode for display)"
    finally:
        if path:
            os.unlink(path)


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return
    if len(args) > 1:
        fail("usage: scripts/esp32-ca.py [host[:port]]")
    target = args[0] if args else host_from_config()
    host, _, port = target.partition(":")
    chain = verified_chain(host, int(port or 443))
    if len(chain) < 3:
        fail(
            f"the verified chain for {host} has {len(chain)} certificate(s); expected leaf, intermediate, root. "
            "Nothing written."
        )
    issuer, root = (ssl.DER_cert_to_PEM_cert(chain[1]), ssl.DER_cert_to_PEM_cert(chain[-1]))
    for name, pem in (("ca-issuer.pem", issuer), ("ca.pem", root)):
        with open(os.path.join(ESP32, name), "w") as f:
            f.write(pem)
    print(f"ca: {host} verified against this computer's trust store ({len(chain)} certificates in the chain)")
    print("ca: wrote device/esp32/ca-issuer.pem  " + describe(issuer))
    print("ca: wrote device/esp32/ca.pem         " + describe(root))
    print('ca: in device/esp32/config.json set  "ca_file": "ca-issuer.pem", "ca_fallback": "ca.pem"')
    print("ca: then scripts/esp32-deploy.sh copies both. Re-run this when the issuer certificate changes")
    print("ca: (the board logs ca_switch when it has had to fall back to the root).")


if __name__ == "__main__":
    main()
