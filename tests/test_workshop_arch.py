"""The workshop template must provision for the machine it runs on (RPi4 arm64)."""
import hashlib

from core.workshop import service


def test_guest_arch_maps_common_machines(monkeypatch):
    for machine, expected in (("x86_64", "x64"), ("AMD64", "x64"),
                              ("aarch64", "arm64"), ("ARM64", "arm64")):
        monkeypatch.setattr(service.platform, "machine", lambda m=machine: m)
        assert service.guest_arch() == expected


def test_unknown_arch_is_preserved(monkeypatch):
    monkeypatch.setattr(service.platform, "machine", lambda: "riscv64")
    assert service.guest_arch() == "riscv64"


def test_provision_script_selects_the_host_arch():
    x64 = service.provision_script("x64")
    arm64 = service.provision_script("arm64")

    assert "node-v[0-9.]*-linux-x64.tar.xz" in x64
    assert "node-v[0-9.]*-linux-arm64.tar.xz" in arm64
    assert "node-v[0-9.]*-linux-x64.tar.xz" not in arm64
    assert "node-v[0-9.]*-linux-arm64.tar.xz" not in x64
    # No tarball means a clear provisioning failure, not a broken Node install.
    assert 'echo "no Node 24 tarball for arm64"' in arm64


def test_template_fingerprint_is_arch_specific():
    digest = lambda s: hashlib.sha256(s.encode()).hexdigest()
    assert digest(service.provision_script("x64")) != digest(service.provision_script("arm64"))
