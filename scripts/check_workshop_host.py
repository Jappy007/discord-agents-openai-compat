"""Check whether this host can run the workshop (and, with --boot, boot one).

Run on the machine that hosts the bot, e.g. on the RPi4:

    python3 scripts/check_workshop_host.py
    python3 scripts/check_workshop_host.py --boot

The second form starts a throwaway microVM and runs `echo ok` in it. It
downloads the base image on first use, so it can take a few minutes.
"""
import argparse
import asyncio
import os
import pathlib
import platform
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from core.workshop import service                      # noqa: E402
from core.workshop.backends.microsandbox import (       # noqa: E402
    RuntimeMissing, pin_runtime, runtime_available)


def report() -> bool:
    machine = platform.machine()
    print(f"machine:        {machine}")
    print(f"workshop arch:  {service.guest_arch()}")
    print(f"python:         {platform.python_version()}")

    kvm = pathlib.Path("/dev/kvm")
    if kvm.exists():
        accessible = os.access(kvm, os.R_OK | os.W_OK)
        print(f"/dev/kvm:       present ({'readable' if accessible else 'NOT readable'})")
        ok = accessible
    else:
        print("/dev/kvm:       MISSING (enable KVM/virtualization on this host)")
        ok = False

    if not runtime_available():
        print("microsandbox:   NOT INSTALLED (pip install -r requirements.txt)")
        return False
    try:
        pin_runtime()
    except RuntimeMissing as e:
        print(f"microsandbox:   {e}")
        return False
    print(f"microsandbox:   bundled runtime pinned ({os.environ.get('MSB_HOME')})")
    return ok


async def boot() -> bool:
    from core.workshop.backends.microsandbox import MicrosandboxBackend, BootFailure
    print("booting a throwaway sandbox (this can pull the base image)...")
    failure: BootFailure | None = await MicrosandboxBackend.for_tests().test_boot()
    if failure is None:
        print("test boot:      OK")
        return True
    print(f"test boot:      FAILED - {failure.reason}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boot", action="store_true", help="actually start a throwaway sandbox")
    args = parser.parse_args()
    basic = report()
    if args.boot:
        basic = asyncio.run(boot()) and basic
    print("RESULT:", "this host can run the workshop" if basic else "see the problems above")
    return 0 if basic else 1


if __name__ == "__main__":
    raise SystemExit(main())
