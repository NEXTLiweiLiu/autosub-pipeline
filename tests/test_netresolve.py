import pytest

from autosub import netresolve


@pytest.fixture(autouse=True)
def _clear_cache():
    netresolve.clear_cache()
    yield
    netresolve.clear_cache()


def test_system_dns_ok_returns_no_pin(monkeypatch):
    monkeypatch.setattr(netresolve, "system_ips", lambda _host: ["1.2.3.4"])
    monkeypatch.setattr(netresolve, "_tls_ok", lambda *a: True)
    monkeypatch.setattr(netresolve, "doh_ips", lambda *a, **k: pytest.fail("DoH should not be used"))
    assert netresolve.pinned_ip_for_host("example.com") is None


def test_polluted_doh_result_is_not_pinned(monkeypatch):
    monkeypatch.setattr(netresolve, "system_ips", lambda _host: ["185.60.216.36"])
    calls = []

    def fake_doh(host, **kwargs):
        calls.append(kwargs.get("refresh", False))
        if kwargs.get("refresh"):
            return ["172.67.129.196"]
        return ["104.244.46.5"]

    monkeypatch.setattr(netresolve, "doh_ips", fake_doh)
    monkeypatch.setattr(
        netresolve,
        "_tls_ok",
        lambda ip, host, port, timeout: ip == "172.67.129.196",
    )
    assert netresolve.pinned_ip_for_host("koreanpornmovie.com") == "172.67.129.196"
    assert calls == [False, True]


def test_cloudflare_fallback_used_when_doh_fails(monkeypatch):
    monkeypatch.setattr(netresolve, "system_ips", lambda _host: ["185.60.216.36"])
    monkeypatch.setattr(netresolve, "doh_ips", lambda *a, **k: ["104.244.46.5"])
    fallback = netresolve.CLOUDFLARE_FALLBACK_IPS[1]
    monkeypatch.setattr(netresolve, "_tls_ok", lambda ip, host, port, timeout: ip == fallback)
    assert netresolve.pinned_ip_for_host("koreanpornmovie.com") == fallback


def test_pinned_ip_for_url_skips_http_and_proxy(monkeypatch):
    monkeypatch.setattr(
        netresolve,
        "proxy_for_url",
        lambda url: "http://127.0.0.1:7890" if "proxied" in url else None,
    )
    monkeypatch.setattr(netresolve, "pinned_ip_for_host", lambda host, port=443: "1.2.3.4")
    assert netresolve.pinned_ip_for_url("http://example.com/x") is None
    assert netresolve.pinned_ip_for_url("https://proxied.example/x") is None
    assert netresolve.pinned_ip_for_url("https://example.com/x") == "1.2.3.4"


def test_pin_cache_avoids_repeated_probes(monkeypatch):
    calls = []

    def fake_ips(host):
        calls.append(host)
        return ["185.60.216.36"]

    monkeypatch.setattr(netresolve, "system_ips", fake_ips)
    monkeypatch.setattr(netresolve, "doh_ips", lambda *a, **k: [])
    monkeypatch.setattr(netresolve, "_tls_ok", lambda *a: False)
    assert netresolve.pinned_ip_for_host("slow.example") is None
    assert netresolve.pinned_ip_for_host("slow.example") is None
    assert calls == ["slow.example"]
