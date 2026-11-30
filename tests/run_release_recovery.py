#!/usr/bin/env python3
"""Exercise signed schema updates across process loss on a disposable local database."""

import argparse
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory

from release_recovery import exercise
from run_database_recovery import executable, interrupt, private_database_core


def run(core, signer):
    with TemporaryDirectory(prefix="nexus-release-recovery-") as tmp:
        directory = Path(tmp)
        private_key, public_key = directory / "signer.key", directory / "signer.pub"
        subprocess.run([signer, "keygen", "-private", str(private_key), "-public", str(public_key)],
                       stdout=subprocess.DEVNULL, check=True, timeout=10)
        with private_database_core(core, release_public_key=public_key) as fixture:
            return fixture.serialize_report(exercise(fixture, signer, private_key, directory))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", required=True, type=executable)
    parser.add_argument("--signer", required=True, type=executable)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    result = run(args.core, args.signer)
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
