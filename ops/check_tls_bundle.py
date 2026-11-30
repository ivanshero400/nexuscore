#!/usr/bin/env python3
"""Check a PEM certificate chain and private key for an HTTPS origin before deployment."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import ssl
import sys
import time


class CheckError(Exception):
    """Public, machine-readable failure code."""


def encrypted_key():
    # Operator automation must never prompt for a passphrase or accept it in argv.
    raise CheckError("encrypted_key")


def handshake(client_context, server_context, host):
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_in, client_out, server_hostname=host)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    peers = ((client, client_out, server_in), (server, server_out, client_in))
    finished = set()
    while len(finished) < len(peers):
        progressed = False
        for peer, outgoing, incoming in peers:
            if peer not in finished:
                try:
                    peer.do_handshake()
                    finished.add(peer)
                    progressed = True
                except ssl.SSLWantReadError:
                    pass
            data = outgoing.read()
            if data:
                incoming.write(data)
                progressed = True
        if not progressed:
            raise CheckError("handshake_failed")
    return client


def check(bundle, ca, host, min_valid_seconds):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        server.load_cert_chain(bundle, password=encrypted_key)
    except (OSError, ValueError):
        raise CheckError("invalid_bundle") from None
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = ssl.TLSVersion.TLSv1_2
    client.hostname_checks_common_name = False
    try:
        client.load_verify_locations(cafile=ca)
    except (OSError, ValueError):
        raise CheckError("invalid_trust_store") from None
    try:
        connection = handshake(client, server, host)
    except ssl.SSLCertVerificationError:
        raise CheckError("certificate_verification_failed") from None
    except (ssl.SSLError, ValueError):
        raise CheckError("handshake_failed") from None
    expires = ssl.cert_time_to_seconds(connection.getpeercert()["notAfter"])
    if expires - time.time() < min_valid_seconds:
        raise CheckError("insufficient_validity")
    return {"host": host, "sha256": hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest(),
            "not_after": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
            "tls_version": connection.version()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, help="PEM leaf, intermediates and matching private key")
    parser.add_argument("--ca", required=True, help="PEM trust anchors used by clients")
    parser.add_argument("--host", required=True, help="Expected DNS name or IP address, without a port")
    parser.add_argument("--min-valid-seconds", type=int, default=0, help="Minimum remaining leaf lifetime")
    args = parser.parse_args()
    if args.min_valid_seconds < 0:
        parser.error("--min-valid-seconds must be nonnegative")
    try:
        print(json.dumps(check(args.bundle, args.ca, args.host, args.min_valid_seconds)))
    except CheckError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)
