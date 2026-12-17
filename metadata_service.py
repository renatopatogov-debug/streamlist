# -*- coding: utf-8 -*-
"""
Serviço de metadados online (Deezer + iTunes), proteção anti-SSRF para download
de capas e leitura/gravação de tags de áudio (mutagen) para uploads locais.
"""
import ipaddress
import re
import socket
import urllib.parse
from pathlib import Path

import requests

UP_EXT = {".mp3", ".m4a", ".mp4", ".opus", ".ogg", ".oga", ".flac", ".wav", ".webm"}
UP_MAX_MB = 300
UP_DIR_MAX_MB = 10000  # teto de 10 GB para biblioteca própria


def deezer_guess(title: str, artist: str = "", limit: int = 5) -> list:
    """Deezer Search API: ótima cobertura de música BR e informa duração."""
    q = " ".join(x for x in [(artist or "").split(",")[0].strip(), (title or "").strip()] if x)
    if len(q) < 2:
        return []
    try:
        r = requests.get("https://api.deezer.com/search", params={"q": q, "limit": max(1, limit)}, timeout=8)
        out = []
        for it in (r.json() or {}).get("data") or []:
            al = it.get("album") or {}
            out.append({
                "title": it.get("title") or "",
                "artist": (it.get("artist") or {}).get("name") or "",
                "album": al.get("title") or "",
                "art_url": al.get("cover_big") or al.get("cover_medium") or "",
                "year": 0,
                "dur": float(it.get("duration") or 0),
                "src": "deezer",
            })
        return out[:limit]
    except Exception:
        return []


def itunes_guess(title: str, artist: str = "", limit: int = 5) -> list:
    """Procura capa/artista/álbum/ano oficiais pelo título na iTunes Search API."""
    q = " ".join(x for x in [(artist or "").split(",")[0].strip(), (title or "").strip()] if x)
    if len(q) < 2:
        return []
    try:
        r = requests.get(
            "https://itunes.apple.com/search",
            params={"term": q, "entity": "song", "media": "music", "country": "BR", "limit": max(1, limit)},
            timeout=8,
        )
        out = []
        for it in (r.json() or {}).get("results") or []:
            art = (it.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            ym = re.search(r"(\d{4})", it.get("releaseDate") or "")
            out.append({
                "title": it.get("trackName") or "",
                "artist": it.get("artistName") or "",
                "album": it.get("collectionName") or "",
                "art_url": art,
                "year": int(ym.group(1)) if ym else 0,
                "dur": round((it.get("trackTimeMillis") or 0) / 1000, 1),
                "src": "itunes",
            })
        return out[:limit]
    except Exception:
        return []


def meta_candidates(title: str, artist: str = "", dur: float = 0.0) -> list:
    """Combina Deezer + iTunes com deduplicação e ordenação por proximidade de duração."""
    cands = []
    for src in (deezer_guess, itunes_guess):
        try:
            cands.extend(src(title, artist))
        except Exception:
            pass
    if dur:
        cands.sort(key=lambda c: abs((c.get("dur") or 0) - dur))
    seen, out = set(), []
    for c in cands:
        k = (c["title"].lower(), c["artist"].lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(c)
    return out


def is_safe_url(url: str) -> bool:
    """Valida URL externa pública bloqueando IPs privados, loopback, link-local ou reservados."""
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("https", "http"):
            return False
        hostname = p.hostname
        if not hostname or hostname.lower() in ("localhost", "127.0.0.1", "::1"):
            return False
        try:
            ip = ipaddress.ip_address(hostname)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or not ip.is_global:
                return False
        except ValueError:
            addr_info = socket.getaddrinfo(hostname, None)
            for item in addr_info:
                ip_str = item[4][0]
                ip = ipaddress.ip_address(ip_str)
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or not ip.is_global:
                    return False
        return True
    except Exception:
        return False


def dl_art(url: str):
    """Baixa a capa (JPEG). Protegido contra SSRF (inclusive redirects) e com limite de 5 MB."""
    cur = str(url or "").strip()
    if not cur:
        return None
    try:
        for _ in range(4):
            if not is_safe_url(cur):
                return None
            with requests.get(cur, timeout=8, stream=True, allow_redirects=False) as r:
                if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location")
                    if not loc:
                        return None
                    cur = urllib.parse.urljoin(cur, loc)
                    continue
                if not r.ok:
                    return None
                content = b""
                for chunk in r.iter_content(chunk_size=64 * 1024):
                    content += chunk
                    if len(content) > 5 * 1024 * 1024:
                        return None
                if content[:3] == b"\xff\xd8\xff":
                    return content
                return None
    except Exception:
        pass
    return None


def up_write_tags(p: Path, title: str = "", artist: str = "", album: str = "",
                  art: bytes | None = None, year: int = 0, genre: str = "") -> bool:
    """Grava título/artista/álbum/ano/gênero/capa dentro do arquivo de áudio."""
    ok = False
    try:
        from mutagen import File as MFile
        m = MFile(str(p), easy=True)
        if m is not None:
            if title:
                m["title"] = [title]
            if artist:
                m["artist"] = [artist]
            if album:
                m["album"] = [album]
            if year:
                m["date"] = [str(year)]
            if genre:
                m["genre"] = [genre]
            m.save()
            ok = True
    except Exception:
        pass
    if not art:
        return ok
    ext = p.suffix.lower()
    try:
        from mutagen import File as MFile
        if ext == ".mp3":
            from mutagen.id3 import ID3, APIC
            tags = ID3(str(p))
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, data=art))
            tags.save()
            ok = True
        elif ext in (".m4a", ".mp4", ".aac"):
            from mutagen.mp4 import MP4, MP4Cover
            mp4 = MP4(str(p))
            mp4.tags["covr"] = [MP4Cover(art, imageformat=MP4Cover.FORMAT_JPEG)]
            mp4.save()
            ok = True
        elif ext == ".flac":
            from mutagen.flac import Picture
            fl = MFile(str(p))
            if fl is not None and hasattr(fl, "pictures"):
                pic = Picture()
                pic.data, pic.mime, pic.type = art, "image/jpeg", 3
                fl.clear_pictures()
                fl.add_picture(pic)
                fl.save()
                ok = True
    except Exception:
        pass
    return ok


def clean_file_stem(stem: str) -> str:
    """Limpa o nome do arquivo para extrair título/artista legíveis."""
    s = stem.strip()
    s = re.sub(r"^\s*\d{1,3}\s*[-._)]\s*", "", s)
    s = re.sub(r"^\s*track\s*\d+\s*[-._)]?\s*", "", s, flags=re.I)
    s = s.replace("_", " ")

    def _seg(m):
        inner = m.group(0).lower()
        if any(k in inner for k in ("feat", "ft.", "part", "remix", "ao vivo", "live", "acústic", "acoustic")):
            return m.group(0)
        if any(k in inner for k in ("official", "oficial", "video", "vídeo", "clipe", "lyric", "audio",
                                    "áudio", "hd", "hq", "4k", "remaster", "download", "descarga",
                                    "www", "http", ".com", ".br", "mp3", "full", "completa", "extended")):
            return ""
        return m.group(0)

    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", _seg, s)
    s = re.sub(r"(?:www\.|https?://)\S+", "", s, flags=re.I)
    s = re.sub(r"\S*\.(?:com|net|org|br)\b", "", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip(" -–_.~")
    return s


def up_meta(p: Path, fallback_name: str = "") -> dict:
    """Lê metadados completos e capa embutida do arquivo de áudio enviado."""
    title = artist = album = genre = ""
    year = 0
    dur = 0.0
    bitrate = 0
    track_no = 0
    art = None
    m = None
    try:
        from mutagen import File as MFile
        try:
            m = MFile(str(p), easy=True)
            if m is not None:
                dur = float(getattr(m.info, "length", 0) or 0)
                bitrate = int(getattr(m.info, "bitrate", 0) or 0)

                def _g(k):
                    v = (m.get(k) or [""])[0]
                    return str(v) if v else ""

                title, artist, album, genre = _g("title"), _g("artist"), _g("album"), _g("genre")
                dt = _g("date") or _g("originaldate")
                y = re.search(r"(\d{4})", dt)
                if y:
                    year = int(y.group(1))
                tn = _g("tracknumber")
                t2 = re.match(r"(\d+)", tn)
                if t2:
                    track_no = int(t2.group(1))
        except Exception:
            m = None
        if m is not None:
            try:
                pics = getattr(m, "pictures") or []
                if pics:
                    art = bytes(pics[0].data)
            except Exception:
                pass
        if not title or not artist or art is None:
            try:
                from mutagen.id3 import ID3
                tags = ID3(str(p))
                _tg = lambda k: (str(tags.get(k)) if tags.get(k) else "")
                if not title:
                    title = _tg("TIT2")
                if not artist:
                    artist = _tg("TPE1")
                if not album:
                    album = _tg("TALB")
                if not genre:
                    genre = _tg("TCON")
                if not year:
                    y = re.search(r"(\d{4})", _tg("TDRC") or _tg("TYER"))
                    if y:
                        year = int(y.group(1))
                if not track_no:
                    t2 = re.match(r"(\d+)", _tg("TRCK"))
                    if t2:
                        track_no = int(t2.group(1))
                if art is None:
                    apic = tags.getall("APIC")
                    if apic:
                        art = bytes(apic[0].data)
            except Exception:
                pass
        if art is None:
            try:
                from mutagen.mp4 import MP4
                mp4 = MP4(str(p))
                tags = mp4.tags or {}
                covr = tags.get("covr")
                if covr:
                    art = bytes(covr[0])
                if not genre:
                    genre = (tags.get("©gen") or [""])[0]
                if not year:
                    y = re.search(r"(\d{4})", str((tags.get("©day") or [""])[0] or ""))
                    if y:
                        year = int(y.group(1))
            except Exception:
                pass
    except Exception:
        pass

    stem = clean_file_stem(Path(fallback_name).stem if fallback_name else p.stem)
    from_tags = bool(title)
    if not title:
        if " - " in stem:
            a, _, t = stem.partition(" - ")
            artist = artist or a.strip()
            title = t.strip() or stem
        else:
            title = stem
    return {
        "title": title[:200],
        "artist": (artist or "Minhas músicas")[:200],
        "album": album[:200],
        "dur": round(dur, 1),
        "art": art,
        "from_tags": from_tags,
        "year": year,
        "genre": genre[:80],
        "track_no": track_no,
        "bitrate": bitrate,
    }
