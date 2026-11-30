# Check and rotate an HTTPS ingress certificate

Use a private origin for the core and terminate client HTTPS at the deployment's ingress. Before activating a renewed certificate, verify the bundle on the operator host with Python 3.10+ and its OpenSSL-backed standard library. For HAProxy's combined PEM, place the leaf first, followed by its intermediate certificates and matching private key. Restrict access to the bundle and provide the trust anchors your clients actually use. Keep the private key out of HTTP requests, MCP calls, logs and command-line values.

```sh
python3 ops/check_tls_bundle.py \
  --bundle /run/private/renewed.pem \
  --ca /etc/nexus/client-roots.pem \
  --host api.example.org \
  --min-valid-seconds 604800
```

The checker performs a client/server TLS handshake entirely in memory. It checks the key pair, presented certificate chain, validity at the operator host's current time and the expected DNS or IP subject alternative name. The optional lifetime requirement applies to the leaf. The example requests seven days of remaining validity. A successful exit prints JSON with the leaf SHA-256 fingerprint (DER), expiry and negotiated TLS version. Record the fingerprint for the live check. An encrypted key that needs a passphrase returns `encrypted_key`. A mismatched pair returns `invalid_bundle`. A trust, identity or chain validity failure returns `certificate_verification_failed`. This check uses the supplied trust roots and does not contact a CA or a revocation service.

## Activate and verify

1. Keep the previous valid certificate and matching key in a protected location. Stage the new bundle on the same filesystem as the persistent certificate file. Give access only to the operator and the proxy process as required by the deployment.
2. For a HAProxy runtime update, use its private administrative Unix socket to stage the bundle with `set ssl cert`. Check the reply, then use `commit ssl cert` for the same configured certificate path. On rejection, abort the pending transaction. The runtime change takes effect on new TLS handshakes.
3. Open a fresh connection to the application's normal hostname using the expected trust store. Compare the served leaf fingerprint against the preflight result. Read a known record with a scoped project credential. When those checks pass, atomically install the same bundle at the proxy's configured path so a restart loads the renewal. If persistence fails, reconcile the live certificate with the file on disk before resuming deployment.
4. Verify the fingerprint and authenticated read again after the next proxy restart. Repeat at each ingress instance if the hostname is served by multiple proxies. Keep the proxy admin socket accessible only to trusted operators.

The local rehearsal exercises a single HAProxy process, a private CA, two core processes and one disposable PostgreSQL instance. [Reproduce the certificate rotation](../tests/README.md#https-certificate-rotation)
