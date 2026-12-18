"""Faixa rápida (InnerTube direto) e o encadeamento com a extração tradicional."""
import pytest


class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


def _ok_payload():
    return {"playabilityStatus": {"status": "OK"}, "streamingData": {"adaptiveFormats": [
        {"mimeType": 'audio/webm; codecs="opus"', "bitrate": 136000, "url": "https://x.googlevideo.com/a?itag=251"},
        {"mimeType": 'audio/mp4; codecs="mp4a.40.2"', "bitrate": 130000, "url": "https://x.googlevideo.com/a?itag=140"},
        {"mimeType": "video/mp4", "bitrate": 900000, "url": "https://x.googlevideo.com/v"},
    ]}}


@pytest.fixture()
def fresh_lane(A):
    A._direct_hist.clear()
    A._direct_last_probe[0] = 0.0
    A._visitor.update(id="CgtTESTE_visitante_000000", at=__import__("time").time())   # sem rede
    yield
    A._direct_hist.clear()


def test_direct_prefers_aac_and_returns_alts(A, monkeypatch, fresh_lane):
    monkeypatch.setattr(A.session, "post", lambda *a, **k: _Resp(_ok_payload()))
    d = A._extract_direct("dQw4w9WgXcQ")
    assert d["client"] == "direto" and "itag=140" in d["url"]      # m4a primeiro: Safari não toca opus
    assert d["alts"] == ["https://x.googlevideo.com/a?itag=251"]
    assert d["headers"]["User-Agent"].startswith("Mozilla/5.0")


def test_direct_login_required_is_an_error(A, monkeypatch, fresh_lane):
    monkeypatch.setattr(A.session, "post", lambda *a, **k: _Resp({"playabilityStatus": {"status": "LOGIN_REQUIRED"}}))
    with pytest.raises(RuntimeError, match="LOGIN_REQUIRED"):
        A._extract_direct("dQw4w9WgXcQ")


def test_extract_uses_direct_lane_first_and_skips_ytdlp(A, monkeypatch, fresh_lane):
    monkeypatch.setattr(A.session, "post", lambda *a, **k: _Resp(_ok_payload()))
    monkeypatch.setattr(A, "_extract_one_adaptive", lambda *a, **k: pytest.fail("yt-dlp não devia rodar"))
    assert A._extract("dQw4w9WgXcQ")["client"] == "direto"


def test_extract_falls_back_to_ytdlp_when_direct_fails(A, monkeypatch, fresh_lane):
    monkeypatch.setattr(A.session, "post", lambda *a, **k: _Resp({"playabilityStatus": {"status": "LOGIN_REQUIRED"}}))
    monkeypatch.setattr(A, "_extract_one_adaptive",
                        lambda vid, clients: {"url": "https://y/a", "headers": {}, "client": A._label(clients), "alts": []})
    assert A._extract("dQw4w9WgXcQ")["client"] != "direto"
    assert list(A._direct_hist) == [False]


def test_extract_skips_direct_when_client_marked_bad(A, monkeypatch, fresh_lane):
    """Pós-403: o stream manda 'avoid' com o rótulo do client que falhou."""
    monkeypatch.setattr(A.session, "post", lambda *a, **k: pytest.fail("direto não devia rodar"))
    monkeypatch.setattr(A, "_extract_one_adaptive",
                        lambda vid, clients: {"url": "https://y/a", "headers": {}, "client": A._label(clients), "alts": []})
    assert A._extract("dQw4w9WgXcQ", avoid={"direto"})["client"] != "direto"


def test_direct_lane_backs_off_when_success_rate_is_low(A, fresh_lane):
    for _ in range(10):
        A._direct_note(False)
    assert A._direct_wanted() is True          # a 1ª sondagem do período é liberada...
    assert A._direct_wanted() is False         # ...e as seguintes esperam 60s
    for _ in range(12):
        A._direct_note(True)                   # recuperou: volta a ser usada sempre
    assert A._direct_wanted() is True and A._direct_wanted() is True


def test_direct_lane_can_be_disabled(A, monkeypatch, fresh_lane):
    monkeypatch.setattr(A, "DIRECT_INNERTUBE", False)
    assert A._direct_wanted() is False


def test_resolve_has_own_rate_limit_bucket(A):
    assert "resolve" in A._RATE_LIMITS and A._RATE_LIMITS["resolve"][0] >= 30


def test_resolve_yields_to_a_user_play(A, client, monkeypatch):
    """Com um play esperando extração, o pré-aquecimento não extrai em paralelo: enfileira."""
    queued = []
    monkeypatch.setattr(A, "_enqueue_warm", lambda ids: queued.extend(ids))
    monkeypatch.setattr(A, "get_stream_data", lambda *a, **k: pytest.fail("não devia extrair agora"))
    A._want("aaaaaaaaaaa")
    try:
        r = client.get("/api/resolve/bbbbbbbbbbb")
    finally:
        A._unwant("aaaaaaaaaaa")
    assert r.json()["url"] is None and queued == ["bbbbbbbbbbb"]


def test_click_retries_when_the_background_extraction_it_joined_fails(A, monkeypatch):
    import concurrent.futures as cf
    broken = cf.Future()
    broken.set_exception(RuntimeError("timeout (padrão)"))
    A._inflight[("ccccccccccc", ())] = broken
    monkeypatch.setattr(A, "_extract", lambda *a, **k: {"url": "https://y/a", "client": "padrão"})
    try:
        assert A.get_stream_data("ccccccccccc", urgent=True)["url"] == "https://y/a"
    finally:
        A._inflight.clear()
        A._stream_cache.pop("ccccccccccc", None)
