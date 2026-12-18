"""Anti-SSRF com DNS fixado, erros sem segredos e /api/health."""
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import metadata_service as MS


def test_private_and_loopback_urls_are_blocked():
    for u in ("http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.5/x", "http://192.168.1.2/x",
              "http://169.254.169.254/latest", "http://[::1]/x", "ftp://1.1.1.1/x", "http://0.0.0.0/x"):
        assert MS.is_safe_url(u) is False, u
    assert MS.is_safe_url("https://1.1.1.1/stream") is True


def test_host_resolving_to_private_ip_is_blocked(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.1.2.3", 443))])
    assert MS.is_safe_url("https://evil.example/x") is False
    with pytest.raises(ValueError):
        MS.safe_get("https://evil.example/x", timeout=2)


def test_mixed_dns_answer_with_one_private_ip_is_blocked(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", ("127.0.0.1", 443))])
    assert MS.is_safe_url("https://evil.example/x") is False


def test_safe_get_connects_to_the_validated_ip_not_to_a_new_dns_answer(monkeypatch):
    """Rebinding: a checagem viu um IP; se o DNS passar a responder outro (ou falhar), a conexão
    TEM de ir no IP validado. Aqui o 'IP validado' é um servidor local de teste."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"pinned-ok")
        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    monkeypatch.setattr(MS, "_resolve_public", lambda host, p=None: ["127.0.0.1"])   # stand-in do IP validado

    real_getaddrinfo = socket.getaddrinfo

    def dns_now_lies(host, *a, **k):
        if host == "127.0.0.1":                      # literal de IP não passa por DNS
            return real_getaddrinfo(host, *a, **k)
        raise socket.gaierror("o DNS não pode ser consultado de novo na conexão")
    monkeypatch.setattr(socket, "getaddrinfo", dns_now_lies)
    try:
        r = MS.safe_get(f"http://rebind.test:{port}/", timeout=5)
        assert r.status_code == 200 and r.content == b"pinned-ok"
        assert getattr(MS._pins, "map", None) in (None, {})          # o pin não vaza para a próxima requisição
    finally:
        srv.shutdown()


def test_safe_get_does_not_follow_redirects(monkeypatch):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302); self.send_header("Location", "http://127.0.0.1:1/secret"); self.end_headers()
        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(MS, "_resolve_public", lambda host, p=None: ["127.0.0.1"])
    try:
        r = MS.safe_get(f"http://r.test:{srv.server_address[1]}/", timeout=5)
        assert r.status_code == 302                                    # quem chama decide (e revalida) o próximo salto
    finally:
        srv.shutdown()


def test_friendly_error_hides_details_from_guests(A):
    raw = RuntimeError(f"http://joao:senha123@proxy.local:3128 {A.BASE}\\x.py: Requested format is not available")
    guest, admin = A._friendly_error(raw), A._friendly_error(raw, admin=True)
    assert "senha123" not in guest and str(A.BASE) not in guest and "pip" not in guest
    assert "senha123" not in admin and str(A.BASE) not in admin and "pip install -U yt-dlp" in admin


def test_health_public_vs_admin(A, client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["ok"] is True
    body = r.json()
    # cliente local = admin: tem as métricas
    assert body["extracoes_max"] == A._EXTRACT_MAX and "faixa_rapida" in body and "ws_salas" in body
