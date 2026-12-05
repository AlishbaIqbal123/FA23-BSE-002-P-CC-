import socket

from shared.discovery import DiscoveryResponder, discover
from shared.netinfo import same_subnet, valid_ipv4
from shared.schemas import ServerAnnouncement
from shared.security import ensure_self_signed_cert, new_pairing_code, spki_sha256, verify_code


def _free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_discovery_roundtrip_loopback():
    port = _free_udp_port()
    resp = DiscoveryResponder(
        lambda peer: ServerAnnouncement(server_id="abc", hostname="h", ip="127.0.0.1",
                                        api_port=8443, gpu_name="Fake", vram_mb=4096, cuda=True),
        port=port, bind="127.0.0.1")
    resp.start()
    try:
        found = discover(timeout=2.0, port=port, targets=["127.0.0.1"])
    finally:
        resp.stop()
    assert len(found) == 1 and found[0].gpu_name == "Fake" and found[0].api_port == 8443


def test_subnet_and_ip_validation():
    assert same_subnet("192.168.50.1", "192.168.50.2", 24)
    assert not same_subnet("192.168.50.1", "192.168.51.2", 24)
    assert valid_ipv4("10.0.0.1") and not valid_ipv4("999.1.1.1") and not valid_ipv4("::1")


def test_cert_pairing(tmp_path):
    cert, key = ensure_self_signed_cert(tmp_path, "host", ["192.168.50.1"])
    assert cert.exists() and key.exists()
    fp = spki_sha256(cert)
    assert len(fp) == 64
    # idempotent: same identity on second call
    ensure_self_signed_cert(tmp_path, "host", ["192.168.50.1"])
    assert spki_sha256(cert) == fp
    code = new_pairing_code()
    assert len(code) == 6 and verify_code(code, code) and not verify_code(code, "000000x")
