"""Private, restartable MinIO fixture with an independent path-style S3 client."""

from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tempfile
import time

from restart import stop as stop_process
from run_queue_recovery import FixtureError, executable


def _ports():
    # Hold both reservations while selecting the ports so the API and console
    # never receive the same ephemeral port.
    with socket.socket() as api, socket.socket() as console:
        api.bind(("127.0.0.1", 0))
        console.bind(("127.0.0.1", 0))
        return api.getsockname()[1], console.getsockname()[1]


class LocalMinIO:
    def __init__(self, binary, directory):
        self._binary = executable(binary)
        self._rclone = executable("rclone")
        self._directory = directory
        self._data = directory / "data"
        self._data.mkdir(mode=0o700)
        self._process = None
        self._api_port, self._console_port = _ports()
        self._bucket = "nexus-mirror-" + secrets.token_hex(8)
        self._access = secrets.token_hex(8)
        self._secret = secrets.token_hex(32)
        self._endpoint = f"http://127.0.0.1:{self._api_port}"
        self._env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
        self._env.update({"TMPDIR": str(directory), "LC_ALL": "C"})
        text = subprocess.check_output(
            [self._binary, "--version"], env=self._env, stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, text=True, timeout=8,
        )
        version = re.search(r"^\S+ version (\S+)", text, re.MULTILINE | re.IGNORECASE)
        if not version:
            raise FixtureError("Cannot determine the MinIO version")
        self.version = version[1]

    @property
    def core_env(self):
        """Environment overrides for a fixture core. Values contain test secrets."""
        return {
            "NEXUS_S3_ENDPOINT": self._endpoint,
            "NEXUS_S3_REGION": "us-east-1",
            "NEXUS_S3_BUCKET": self._bucket,
            "NEXUS_S3_ACCESS_KEY_ID": self._access,
            "NEXUS_S3_SECRET_ACCESS_KEY": self._secret,
            "NEXUS_S3_LOCAL_TEST": "true",
        }

    def start(self):
        """Start or restart MinIO on its original API/console ports and data path."""
        if self._process is not None and self._process.poll() is None:
            return
        self._process = subprocess.Popen(
            [self._binary, "--certs-dir", str(self._directory / "certs"), "server", "--address", f"127.0.0.1:{self._api_port}",
             "--console-address", f"127.0.0.1:{self._console_port}", str(self._data)],
            cwd=self._directory, env={**self._env, "MINIO_ROOT_USER": self._access,
                                     "MINIO_ROOT_PASSWORD": self._secret, "MINIO_SITE_REGION": "us-east-1",
                                     "MINIO_UPDATE": "off", "MINIO_CALLHOME_ENABLE": "off"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, umask=0o077,
        )
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if self._process.poll() is not None:
                    raise FixtureError("MinIO exited before local storage became ready")
                try:
                    with closing(http.client.HTTPConnection("127.0.0.1", self._api_port, timeout=1)) as conn:
                        conn.request("GET", "/minio/health/ready")
                        if conn.getresponse().status == 200:
                            return
                except (OSError, http.client.HTTPException):
                    pass
                time.sleep(0.1)
            raise FixtureError("The local MinIO readiness deadline expired")
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self._process is not None:
            stop_process(self._process)
            self._process = None

    def _s3(self, operation, target, *flags):
        env = {
            **self._env,
            "AWS_EC2_METADATA_DISABLED": "true",
            "RCLONE_CONFIG_NEXUSTEST_TYPE": "s3",
            "RCLONE_CONFIG_NEXUSTEST_PROVIDER": "Minio",
            "RCLONE_CONFIG_NEXUSTEST_ENV_AUTH": "false",
            "RCLONE_CONFIG_NEXUSTEST_ACCESS_KEY_ID": self._access,
            "RCLONE_CONFIG_NEXUSTEST_SECRET_ACCESS_KEY": self._secret,
            "RCLONE_CONFIG_NEXUSTEST_REGION": "us-east-1",
            "RCLONE_CONFIG_NEXUSTEST_ENDPOINT": self._endpoint,
            "RCLONE_CONFIG_NEXUSTEST_FORCE_PATH_STYLE": "true",
            "RCLONE_CONFIG_NEXUSTEST_ACL": "private",
            "RCLONE_CONFIG_NEXUSTEST_BUCKET_ACL": "private",
        }
        cmd = [self._rclone, "--config", os.devnull, "--cache-dir", str(self._directory / "cache"), "--contimeout", "2s", "--timeout", "5s",
               "--low-level-retries", "1", "--retries", "1", operation, target, *flags]
        try:
            result = subprocess.run(cmd, env=env, cwd=self._directory, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12)
        except (OSError, subprocess.TimeoutExpired):
            raise FixtureError(f"The independent local S3 client failed during {operation}") from None
        if result.returncode:
            raise FixtureError(f"Local S3 {operation} failed (exit {result.returncode})")
        return result.stdout

    def _object(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"nexuscore/[a-f0-9]{24}/files/[a-f0-9]{64}", key):
            raise ValueError("Specify the exact project file object key, without a bucket prefix")
        return f"nexustest:{self._bucket}/{key}"

    def head_object(self, key):
        """Return (size_bytes, original_filename_metadata) for the exact fixture object."""
        raw = self._s3("lsjson", self._object(key), "--stat", "--metadata")
        info = json.loads(raw)
        if not isinstance(info, dict) or info.get("IsDir") is not False or not isinstance(info.get("Size"), int):
            raise FixtureError("The independent S3 client did not return the requested object")
        metadata = {k.lower().removeprefix("x-amz-meta-"): v for k, v in (info.get("Metadata") or {}).items()}
        filename = metadata.get("nexus-name")
        if not isinstance(filename, str):
            raise FixtureError("The remote object lacks the NexusCore filename metadata")
        return info["Size"], filename

    def read_object(self, key):
        """Return (payload_bytes, original_filename_metadata) using independent S3 requests."""
        size, filename = self.head_object(key)
        if not 0 <= size <= 1 << 20:
            raise FixtureError("The remote fixture object exceeds the attachment size limit")
        payload = self._s3("cat", self._object(key), "--head", str((1 << 20) + 1))
        if len(payload) != size:
            raise FixtureError("The independently read bytes do not match the remote object size")
        return payload, filename

    def replace_object(self, key, content, filename):
        """Put controlled replacement bytes and filename metadata into the private bucket."""
        if not isinstance(content, bytes) or not 1 <= len(content) <= 1 << 20:
            raise ValueError("Supply fixture content between one byte and one MiB")
        if not isinstance(filename, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", filename) or ".." in filename:
            raise ValueError("Supply a valid attachment filename")
        target = self._object(key)
        # rclone 1.60 passes custom metadata on file copies. Its streaming rcat
        # path omits metadata even when --metadata-set was supplied.
        with tempfile.NamedTemporaryFile(dir=self._directory) as source:
            source.write(content)
            source.flush()
            self._s3("copyto", source.name, target, "--ignore-times", "--no-traverse",
                     "--metadata", "--metadata-set", "nexus-name=" + filename)


@contextmanager
def local_minio(binary):
    """Yield an isolated filesystem-backed MinIO with a newly created private S3 bucket."""
    with tempfile.TemporaryDirectory(prefix="nexus-minio-") as tmp:
        fixture = LocalMinIO(binary, Path(tmp))
        try:
            fixture.start()
            fixture._s3("mkdir", "nexustest:" + fixture._bucket)
            yield fixture
        finally:
            fixture.stop()
