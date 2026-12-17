"""Integração opcional Hi-Fi (Tidal via API compatível com hifi-restapi).

Fluxo:
  1. Busca a faixa na API Hi-Fi por título + artista
  2. Obtém o manifesto (URL direta BTS ou DASH MPD em base64)
  3. Baixa direto ou remuxa o manifesto DASH via FFmpeg para FLAC
  4. Permite ao caller substituir o cache do YouTube pelo FLAC do Tidal,
     mantendo o YouTube intacto como fallback caso qualquer etapa falhe.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path

import requests

_NOISE_RE = re.compile(
    r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric(?:s)?)|"
    r"lyric(?:s)?|audio|hd|4k|hq|visualizer|clipe\s*oficial|ao\s*vivo|live)[\)\]]",
    re.IGNORECASE,
)


def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii")
    s = _NOISE_RE.sub("", s)
    s = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    return s


def _clean_query(title: str, artist: str) -> str:
    t = _NOISE_RE.sub("", str(title or "")).strip()
    a = str(artist or "").strip()
    if a and a.lower() not in t.lower():
        return f"{t} {a}".strip()
    return t or a


def _extract_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("items", "tracks", "results"):
        val = payload.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    data = payload.get("data")
    if isinstance(data, dict):
        return _extract_items(data)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    tracks = payload.get("tracks")
    if isinstance(tracks, dict):
        return _extract_items(tracks)
    return []


def _item_artist_text(item: dict) -> str:
    artists = item.get("artists")
    if isinstance(artists, list):
        names = [a.get("name", "") for a in artists if isinstance(a, dict)]
        if names:
            return " ".join(names)
    art = item.get("artist")
    if isinstance(art, dict):
        return str(art.get("name") or "")
    return str(art or "")


def _score_candidate(item: dict, want_title: str, want_artist: str) -> float:
    it_title = _norm_text(item.get("title") or item.get("name") or "")
    if not it_title:
        return -1.0
    wt = _norm_text(want_title)
    wa = _norm_text(want_artist)
    score = 0.0
    if wt:
        if it_title == wt:
            score += 6.0
        elif wt in it_title or it_title in wt:
            score += 3.5
        else:
            wt_words = set(wt.split())
            it_words = set(it_title.split())
            if wt_words and it_words:
                overlap = len(wt_words & it_words) / max(len(wt_words), 1)
                score += overlap * 3.0
    if wa:
        ia = _norm_text(_item_artist_text(item))
        if ia:
            if wa in ia or ia in wa:
                score += 3.0
            else:
                wa_words = set(wa.split())
                ia_words = set(ia.split())
                if wa_words & ia_words:
                    score += 1.5
    q = str(item.get("audioQuality") or "").upper()
    if "HI_RES" in q:
        score += 0.6
    elif "LOSSLESS" in q:
        score += 0.4
    return score


def search_tidal_track(
    api_url: str,
    title: str,
    artist: str = "",
    session: requests.Session | None = None,
    timeout: float = 8.0,
) -> dict | None:
    base = (api_url or "").strip().rstrip("/")
    if not base:
        return None
    query = _clean_query(title, artist)
    if not query:
        return None
    cli = session or requests
    try:
        r = cli.get(f"{base}/search/", params={"s": query}, timeout=timeout)
        if r.status_code >= 400:
            return None
        data = r.json()
    except Exception:
        return None

    items = _extract_items(data)
    if not items:
        return None

    best, best_score = None, -1.0
    for it in items[:15]:
        sc = _score_candidate(it, title, artist)
        if sc > best_score and it.get("id") is not None:
            best, best_score = it, sc
    if best is None or best_score < 2.0:
        return None
    return {
        "id": best["id"],
        "title": best.get("title") or best.get("name") or title,
        "artist": _item_artist_text(best) or artist,
        "audioQuality": best.get("audioQuality") or "LOSSLESS",
    }


def _decode_manifest_payload(data: dict) -> dict | None:
    if not isinstance(data, dict):
        return None
    inner = data.get("data") if isinstance(data.get("data"), dict) else data

    direct_url = inner.get("OriginalTrackUrl") or inner.get("url")
    if isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
        return {"kind": "direct", "url": direct_url, "mime": inner.get("mimeType") or "audio/flac"}

    urls = inner.get("urls")
    if isinstance(urls, list) and urls and isinstance(urls[0], str) and urls[0].startswith(("http://", "https://")):
        return {"kind": "direct", "url": urls[0], "mime": inner.get("mimeType") or "audio/flac"}

    manifest_b64 = inner.get("manifest")
    if not isinstance(manifest_b64, str) or not manifest_b64.strip():
        return None
    try:
        raw = base64.b64decode(manifest_b64.strip()).decode("utf-8", errors="replace")
    except Exception:
        return None

    mime = str(inner.get("manifestMimeType") or "").lower()
    raw_stripped = raw.lstrip()
    if "dash+xml" in mime or raw_stripped.startswith("<"):
        return {"kind": "dash", "mpd_xml": raw, "mime": "audio/flac"}

    try:
        bts = json.loads(raw)
        bts_urls = bts.get("urls") if isinstance(bts, dict) else None
        if isinstance(bts_urls, list) and bts_urls and isinstance(bts_urls[0], str):
            return {
                "kind": "direct",
                "url": bts_urls[0],
                "mime": (bts.get("mimeType") if isinstance(bts, dict) else None) or "audio/flac",
            }
    except Exception:
        pass
    return None


def fetch_tidal_manifest(
    api_url: str,
    track_id,
    quality: str = "LOSSLESS",
    session: requests.Session | None = None,
    timeout: float = 10.0,
) -> dict | None:
    base = (api_url or "").strip().rstrip("/")
    if not base or track_id is None:
        return None
    cli = session or requests
    q = (quality or "LOSSLESS").strip().upper()
    if q not in ("LOSSLESS", "HI_RES_LOSSLESS"):
        q = "LOSSLESS"

    for ep in ("/track/", "/dash/"):
        try:
            r = cli.get(f"{base}{ep}", params={"id": str(track_id), "quality": q}, timeout=timeout)
            if r.status_code >= 400:
                continue
            parsed = _decode_manifest_payload(r.json())
            if parsed is not None:
                return parsed
        except Exception:
            continue
    return None


def _detect_audio_mime(path: Path, fallback: str = "audio/flac") -> str:
    try:
        with open(path, "rb") as f:
            head = f.read(16)
        if head.startswith(b"fLaC"):
            return "audio/flac"
        if b"ftyp" in head[4:12]:
            return "audio/mp4"
        if head.startswith(b"OggS"):
            return "audio/ogg"
    except Exception:
        pass
    return fallback or "audio/flac"


def download_hifi_to_file(
    manifest_info: dict,
    dest_part: Path,
    ffmpeg_bin: str | None = None,
    session: requests.Session | None = None,
    timeout: float = 60.0,
) -> tuple[bool, str]:
    if not isinstance(manifest_info, dict):
        return (False, "manifesto inválido")
    kind = manifest_info.get("kind")

    if kind == "direct":
        url = manifest_info.get("url") or ""
        if not url.startswith(("http://", "https://")):
            return (False, "URL de stream inválida")
        cli = session or requests
        try:
            with cli.get(url, stream=True, timeout=(10, timeout)) as r:
                if r.status_code >= 400:
                    return (False, f"HTTP {r.status_code} no stream Hi-Fi")
                n = 0
                with open(dest_part, "wb") as f:
                    for chunk in r.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            f.write(chunk)
                            n += len(chunk)
            if n < 16384:
                dest_part.unlink(missing_ok=True)
                return (False, "arquivo Hi-Fi vazio ou incompleto")
            mime = _detect_audio_mime(dest_part, manifest_info.get("mime") or "audio/flac")
            return (True, mime)
        except Exception as e:
            dest_part.unlink(missing_ok=True)
            return (False, f"falha no download Hi-Fi: {e}")

    if kind == "dash":
        mpd_xml = manifest_info.get("mpd_xml") or ""
        if not mpd_xml.strip():
            return (False, "manifesto DASH vazio")
        ff = ffmpeg_bin or shutil.which("ffmpeg")
        if not ff:
            return (False, "ffmpeg não encontrado para remux DASH")
        mpd_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".mpd", encoding="utf-8", delete=False, dir=str(dest_part.parent)
            ) as tf:
                tf.write(mpd_xml)
                mpd_path = Path(tf.name)
            cmd = [
                ff,
                "-y",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,http,https,tcp,tls,crypto",
                "-i",
                str(mpd_path),
                "-vn",
                "-c:a",
                "flac",
                "-f",
                "flac",
                str(dest_part),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(30, int(timeout)))
            if proc.returncode != 0 or not dest_part.is_file() or dest_part.stat().st_size < 16384:
                dest_part.unlink(missing_ok=True)
                err = (proc.stderr or "").strip().splitlines()[-1:] or ["erro no ffmpeg"]
                return (False, f"ffmpeg DASH falhou: {err[0]}")
            return (True, "audio/flac")
        except Exception as e:
            dest_part.unlink(missing_ok=True)
            return (False, f"falha ao processar DASH: {e}")
        finally:
            if mpd_path is not None:
                try:
                    mpd_path.unlink(missing_ok=True)
                except Exception:
                    pass

    return (False, "tipo de manifesto não suportado")
