"""Disposable, volume-backed vault key custody for the local recovery rehearsal."""

from contextlib import ExitStack, contextmanager
import secrets
import subprocess

from run_queue_recovery import FixtureError, local_docker


LABEL = "io.nexuscore.recovery-key-owner"
IMAGE = "alpine:3.23"
KEY_DIR = "/run/nexus-vault-key"
KEY_FILE = KEY_DIR + "/master.key"


class _Custody:
    def __init__(self, docker, cleanup):
        self._docker = docker
        self._cleanup = cleanup
        self._owner = secrets.token_hex(16)
        self._source = None
        self._escrow = None
        self._wrong = None
        self._recovered = None

    def _command(self, args, *, check=True):
        result = subprocess.run([*self._docker, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=25)
        if check and result.returncode:
            raise FixtureError("The local vault key fixture could not complete a Docker operation")
        return result

    def _owns(self, kind, name):
        args = ["volume", "inspect"] if kind == "volume" else ["inspect", "--type", "container"]
        property_name = ".Labels" if kind == "volume" else ".Config.Labels"
        fmt = '{{index ' + property_name + ' "' + LABEL + '"}}'
        result = self._command([*args, "--format", fmt, name], check=False)
        return result.returncode == 0 and result.stdout.decode().strip() == self._owner

    def _remove_volume(self, name):
        if self._owns("volume", name):
            result = self._command(["volume", "rm", name], check=False)
            if result.returncode:
                raise FixtureError("Release fixture core containers before retiring their key volumes")

    def _volume(self, role):
        name = "nexus-recovery-key-" + self._owner + "-" + role
        self._cleanup.callback(self._remove_volume, name)
        self._command(["volume", "create", "--label", LABEL + "=" + self._owner, name])
        if not self._owns("volume", name):
            raise FixtureError("The vault key volume is not owned by the current fixture")
        return name

    def _helper(self, mounts, script, *, app_user=False):
        name = "nexus-key-helper-" + secrets.token_hex(12)
        args = ["run", "--pull=never", "--rm", "--name", name, "--label", LABEL + "=" + self._owner,
                "--network", "none", "--read-only", "--security-opt", "no-new-privileges", "--cap-drop", "ALL"]
        args += ["--user", "65532:65532"] if app_user else ["--cap-add", "CHOWN"]
        for volume, dest, read_only in mounts:
            config = f"type=volume,src={volume},dst={dest},volume-nocopy"
            args += ["--mount", config + (",readonly" if read_only else "")]
        try:
            self._command([*args, IMAGE, "sh", "-eu", "-c", script])
        finally:
            if self._owns("container", name):
                self._command(["rm", "--force", name])

    def _provision(self):
        self._source = self._volume("source")
        self._escrow = self._volume("escrow")
        self._wrong = self._volume("wrong")
        self._helper([(self._source, "/source", False), (self._escrow, "/escrow", False),
                      (self._wrong, "/wrong", False)], r"""
            umask 077
            chmod 0700 /source /escrow /wrong
            for path in /source/master.key /wrong/master.key; do
                od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$path"
                test "$(wc -c < "$path")" -eq 64
            done
            cp /source/master.key /escrow/original
            chmod 0400 /source/master.key /escrow/original /wrong/master.key
            cmp -s /source/master.key /escrow/original
            if cmp -s /wrong/master.key /escrow/original; then exit 1; fi
            test "$(stat -c '%a:%u:%g' /escrow/original)" = 400:0:0
            chown 65532:65532 /source/master.key /wrong/master.key /source /wrong
        """)
        self._verify_app_file(self._source)
        self._verify_app_file(self._wrong)

    def _verify_app_file(self, volume):
        self._helper([(volume, "/key", True)], r"""
            test -f /key/master.key && test ! -L /key/master.key
            test "$(stat -c '%a:%u:%g' /key/master.key)" = 400:65532:65532
            test "$(wc -c < /key/master.key)" -eq 64
        """, app_user=True)

    @staticmethod
    def _mount_args(volume):
        return ["--mount", f"type=volume,src={volume},dst={KEY_DIR},readonly,volume-nocopy",
                "--env", "NEXUS_VAULT_KEY_FILE=" + KEY_FILE]

    @property
    def source_args(self):
        if self._source is None:
            raise FixtureError("The fixture source key has been retired")
        return self._mount_args(self._source)

    @property
    def wrong_args(self):
        return self._mount_args(self._wrong)

    def retire_source(self):
        """Remove the original application key after the caller releases its mount."""
        if self._source is not None:
            if not self._owns("volume", self._source):
                raise FixtureError("Cannot retire a missing or unrelated source key volume")
            self._remove_volume(self._source)
            self._source = None

    def recover_args(self):
        """Materialize escrow on fresh storage and return its read-only Docker arguments."""
        if self._source is not None:
            raise FixtureError("Retire the original fixture key volume before recovery")
        if self._recovered is None:
            recovered = self._volume("restored")
            self._helper([(self._escrow, "/escrow", True), (recovered, "/restored", False)], r"""
                umask 077
                test "$(stat -c '%a:%u:%g' /escrow/original)" = 400:0:0
                chmod 0700 /restored
                cp /escrow/original /restored/master.key
                chmod 0400 /restored/master.key
                cmp -s /escrow/original /restored/master.key
                chown 65532:65532 /restored/master.key /restored
            """)
            self._verify_app_file(recovered)
            self._recovered = recovered
        return self._mount_args(self._recovered)


@contextmanager
def recovery_vault_keys():
    """Keep mounted source, escrow and recovery material off host paths and SQL dumps."""
    with ExitStack() as cleanup:
        custody = _Custody(local_docker(), cleanup)
        custody._provision()
        yield custody
