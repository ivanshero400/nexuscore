"""Exercise the offline TLS bundle checker with a DNS leaf issued by an intermediate CA."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "ops" / "check_tls_bundle.py"
HOST = "private.nexus.test"


class TLSBundleChain(unittest.TestCase):
    def test_intermediate_chain_and_unattended_key_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def openssl(*args):
                subprocess.run(["openssl", *args], cwd=folder, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10,
                               umask=0o077, check=True)

            def bundle(name, *parts):
                with open(folder / name, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as pem:
                    for part in parts:
                        pem.write((folder / part).read_bytes())

            def check(name, ca="root.pem", *options):
                result = subprocess.run([sys.executable, str(TOOL), "--bundle", name, "--ca", ca,
                                         "--host", HOST, *options], cwd=folder, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=10)
                if result.returncode:
                    self.assertEqual(result.stdout, "")
                    return result.returncode, json.loads(result.stderr)
                self.assertEqual(result.stderr, "")
                return 0, json.loads(result.stdout)

            key_args = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
            for ca in ("root", "unrelated"):
                openssl("req", "-x509", "-days", "2", *key_args, "-subj", "/CN=" + ca,
                        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
                        "-keyout", ca + ".key", "-out", ca + ".pem")
            for name, issuer, extensions in (
                ("intermediate", "root", "basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign"),
                ("leaf", "intermediate", f"basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:{HOST}")
            ):
                openssl("req", "-new", *key_args, "-subj", "/CN=" + name,
                        "-keyout", name + ".key", "-out", name + ".csr")
                (folder / "ext.cnf").write_text(extensions + "\n")
                openssl("x509", "-req", "-days", "1", "-in", name + ".csr", "-CA", issuer + ".pem",
                        "-CAkey", issuer + ".key", "-set_serial", "42", "-extfile", "ext.cnf", "-out", name + ".pem")

            bundle("valid.pem", "leaf.pem", "intermediate.pem", "leaf.key")
            bundle("incomplete.pem", "leaf.pem", "leaf.key")
            with open(folder / "pass", "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as secret:
                secret.write(secrets.token_hex(24) + "\n")
            openssl("pkey", "-in", "leaf.key", "-aes256", "-passout", "file:pass", "-out", "encrypted.key")
            bundle("locked.pem", "leaf.pem", "intermediate.pem", "encrypted.key")

            code, metadata = check("valid.pem")
            self.assertEqual(code, 0)
            leaf = ssl.PEM_cert_to_DER_cert((folder / "leaf.pem").read_text())
            self.assertEqual(metadata["sha256"], hashlib.sha256(leaf).hexdigest())
            self.assertGreater(datetime.fromisoformat(metadata["not_after"]), datetime.now(timezone.utc))
            self.assertEqual(check("incomplete.pem"), (1, {"error": "certificate_verification_failed"}))
            self.assertEqual(check("valid.pem", "unrelated.pem"), (1, {"error": "certificate_verification_failed"}))
            self.assertEqual(check("locked.pem"), (1, {"error": "encrypted_key"}))


if __name__ == "__main__":
    unittest.main()
