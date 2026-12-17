# -*- coding: utf-8 -*-
"""
Serviço de letras multi-fonte do StremMusic:
1º LRCLIB (lrclib.net — gratuito, sem chave): letra simples + sincronizada (LRC)
2º YouTube Music via ytmusicapi (letra simples) — funciona mesmo sem login
"""
import concurrent.futures as cf
import re
import threading
from typing import Callable

import requests

LRCLIB_UA = "StremMusic/1.0 (player web pessoal)"
_JUNK_RE = re.compile(
    r"\((?:[^)]*?(?:official|video|audio|lyrics?|visualizer|hd|hq|4k)[^)]*)\)"
    r"|\[[^\]]*\]"
    r"|\((?:feat|ft|prod)\.?\s[^)]*\)",
    re.I,
)


def clean_title_for_lyrics(t: str) -> str:
    """'Musica (Official Video) [HD]' → 'Musica' — melhora muito a busca no LRCLIB."""
    t = _JUNK_RE.sub(" ", t or "")
    return re.sub(r"\s+", " ", t).strip(" -–—|")


def lrclib_fetch(title: str, artist: str, duration=None):
    """Procura no LRCLIB. Devolve (plain, synced) ou None."""
    if not title:
        return None
    params = {"track_name": title}
    if artist:
        params["artist_name"] = artist
    try:
        r = requests.get(
            "https://lrclib.net/api/search",
            params=params,
            headers={"User-Agent": LRCLIB_UA},
            timeout=8,
        )
        if r.status_code != 200:
            return None
        recs = r.json() or []
    except Exception:
        return None
    if not recs:
        return None

    def score(rec):
        s = 0.0
        if rec.get("syncedLyrics"):
            s += 2.0
        if rec.get("plainLyrics"):
            s += 0.5
        try:
            if duration and rec.get("duration"):
                d = abs(float(rec["duration"]) - float(duration))
                if d < 2:
                    s += 3.0
                elif d < 6:
                    s += 1.0
                elif d > 25:
                    s -= 2.0
        except Exception:
            pass
        return s

    recs.sort(key=score, reverse=True)
    best = recs[0]
    if score(best) <= 0:
        return None
    return (
        (best.get("plainLyrics") or "").strip() or None,
        (best.get("syncedLyrics") or "").strip() or None,
    )


def ytm_lyrics_fetch(video_id: str, yt_providers: tuple = ()):
    """Consulta instâncias de YTMusic (ou callables lazy) para obter letra simples."""
    def _try(inst):
        try:
            obj = inst() if callable(inst) else inst
            if obj is None:
                return None
            watch = obj.get_watch_playlist(videoId=video_id)
            bid = (watch or {}).get("lyrics")
            if not bid:
                return None
            d = obj.get_lyrics(bid) or {}
            return (d.get("lyrics") or "").strip() or None
        except Exception:
            return None

    for provider in yt_providers:
        txt = _try(provider)
        if txt:
            return txt
    return None


def fetch_lyrics_multi(video_id: str, title: str = "", artist: str = "", duration=None, yt_providers: tuple = ()):
    """Multi-fonte: LRCLIB (com LRC sincronizada) → YouTube Music.
    Devolve {source, lyrics, synced} ou None."""
    clean_t = clean_title_for_lyrics(title)
    main_artist = (artist or "").split(",")[0].strip()
    if clean_t:
        got = lrclib_fetch(clean_t, main_artist, duration)
        if got and (got[0] or got[1]):
            plain, synced = got
            return {"source": "LRCLIB", "lyrics": plain or synced, "synced": synced or None}
    txt = ytm_lyrics_fetch(video_id, yt_providers)
    if txt:
        return {"source": "YouTube Music", "lyrics": txt, "synced": None}
    return None


class LyricsResolver:
    """Single-flight + cache em memória limitado para consultas de letras."""

    def __init__(self, yt_providers_fn: Callable[[], tuple], max_workers: int = 2):
        self._yt_providers_fn = yt_providers_fn
        self.pool = cf.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="lyrics")
        self.lock = threading.Lock()
        self.cache: dict[str, dict | None] = {}
        self.inflight: dict[str, cf.Future] = {}

    def resolve(self, video_id: str, title: str = "", artist: str = "", duration=None) -> tuple[dict | None, bool]:
        """Retorna (dados_ou_None, veio_do_cache)."""
        with self.lock:
            if video_id in self.cache:
                return self.cache[video_id], True
            fut = self.inflight.get(video_id)
            if fut is None:
                fut = self.pool.submit(
                    fetch_lyrics_multi,
                    video_id,
                    title,
                    artist,
                    duration or None,
                    self._yt_providers_fn(),
                )
                self.inflight[video_id] = fut

        timed_out = False
        try:
            res = fut.result(timeout=45)
        except Exception:
            res = None
            timed_out = True
        finally:
            with self.lock:
                self.inflight.pop(video_id, None)
                if len(self.cache) > 200:
                    for k_old in list(self.cache)[:100]:
                        self.cache.pop(k_old, None)
                if not timed_out:
                    self.cache[video_id] = res
        return res, False
