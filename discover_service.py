# -*- coding: utf-8 -*-
"""
Serviço de descoberta de Podcasts (YouTube Music) e Rádios Ao Vivo (Radio Browser API).
"""
import requests

from metadata_service import is_safe_url

_RB_MIRRORS = (
    "https://de1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
)
_RB_HEADERS = {"User-Agent": "StremMusic/1.0"}


def _pick_thumb(thumbs) -> str:
    if isinstance(thumbs, list) and thumbs:
        return str((thumbs[-1] or {}).get("url") or (thumbs[0] or {}).get("url") or "")
    return ""


def _join_authors(authors) -> str:
    if isinstance(authors, list):
        return ", ".join(str(a.get("name") or "") for a in authors if isinstance(a, dict) and a.get("name"))
    if isinstance(authors, dict):
        return str(authors.get("name") or "")
    return str(authors or "")


def search_podcasts(yt_inst, query: str, limit: int = 16) -> dict:
    """Busca programas (shows) e episódios de podcasts via ytmusicapi."""
    q = (query or "").strip()
    if not q:
        return {"shows": [], "episodes": []}

    shows, episodes = [], []
    try:
        raw_shows = yt_inst.search(q, filter="podcasts", limit=limit) or []
    except Exception:
        raw_shows = []
    for it in raw_shows:
        if not isinstance(it, dict):
            continue
        bid = str(it.get("browseId") or "")
        if not bid:
            continue
        shows.append({
            "kind": "podcast",
            "browseId": bid,
            "title": str(it.get("title") or "Podcast"),
            "author": _join_authors(it.get("author") or it.get("artists")),
            "thumbnail": _pick_thumb(it.get("thumbnails")),
        })

    try:
        raw_eps = yt_inst.search(q, filter="episodes", limit=limit) or []
    except Exception:
        raw_eps = []
    for it in raw_eps:
        if not isinstance(it, dict):
            continue
        vid = str(it.get("videoId") or "")
        if not vid:
            continue
        pod = it.get("podcast") or {}
        episodes.append({
            "kind": "episode",
            "isPodcast": True,
            "videoId": vid,
            "title": str(it.get("title") or "Episódio"),
            "artist": str(pod.get("name") or _join_authors(it.get("artists")) or "Podcast"),
            "podcastId": str(pod.get("id") or ""),
            "duration": str(it.get("duration") or ""),
            "date": str(it.get("date") or ""),
            "thumbnail": _pick_thumb(it.get("thumbnails")) or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })

    return {"shows": shows[:limit], "episodes": episodes[:limit]}


def get_podcast_detail(yt_inst, browse_id: str) -> dict | None:
    """Retorna metadados de um programa e sua lista de episódios."""
    bid = (browse_id or "").strip()
    if not bid:
        return None
    try:
        d = yt_inst.get_podcast(bid)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None

    author = _join_authors(d.get("author"))
    show_title = str(d.get("title") or "Podcast")
    show_thumb = _pick_thumb(d.get("thumbnails"))
    episodes = []
    for ep in d.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        vid = str(ep.get("videoId") or "")
        if not vid:
            continue
        episodes.append({
            "kind": "episode",
            "isPodcast": True,
            "videoId": vid,
            "title": str(ep.get("title") or "Episódio"),
            "artist": author or show_title,
            "podcastId": bid,
            "podcastTitle": show_title,
            "duration": str(ep.get("duration") or ""),
            "date": str(ep.get("date") or ""),
            "description": str(ep.get("description") or "")[:240],
            "thumbnail": _pick_thumb(ep.get("thumbnails")) or show_thumb or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return {
        "browseId": bid,
        "title": show_title,
        "author": author,
        "description": str(d.get("description") or ""),
        "thumbnail": show_thumb,
        "episodes": episodes,
    }


def search_live_radios(query: str = "", country: str = "BR", tag: str = "", limit: int = 30) -> list[dict]:
    """Busca estações de rádio ao vivo na Radio Browser API (gratuita, sem chave)."""
    params: dict[str, object] = {
        "limit": max(1, min(60, int(limit or 30))),
        "hidebroken": "true",
        "order": "clickcount",
        "reverse": "true",
    }
    q = (query or "").strip()
    t = (tag or "").strip()
    c = (country or "").strip().upper()
    if q:
        params["name"] = q
    if t:
        params["tag"] = t
    if c and len(c) == 2 and not q and not t:
        params["countrycode"] = c
    elif c and len(c) == 2 and c != "ALL":
        params["countrycode"] = c

    raw = None
    for base in _RB_MIRRORS:
        try:
            r = requests.get(f"{base}/json/stations/search", params=params, headers=_RB_HEADERS, timeout=8)
            if r.ok:
                raw = r.json()
                break
        except Exception:
            continue
    if not isinstance(raw, list):
        return []

    out = []
    seen = set()
    for st in raw:
        if not isinstance(st, dict):
            continue
        url = str(st.get("url_resolved") or st.get("url") or "").strip()
        uuid_s = str(st.get("stationuuid") or "").strip()
        if not uuid_s or not url or uuid_s in seen or not is_safe_url(url):
            continue
        seen.add(uuid_s)
        fav = str(st.get("favicon") or "").strip()
        if fav and not fav.startswith(("https://", "http://")):
            fav = ""
        out.append({
            "stationuuid": uuid_s,
            "name": str(st.get("name") or "Rádio").strip(),
            "country": str(st.get("countrycode") or st.get("country") or ""),
            "tags": str(st.get("tags") or "")[:120],
            "bitrate": int(st.get("bitrate") or 0),
            "codec": str(st.get("codec") or ""),
            "favicon": fav,
            "streamUrl": url,
            "isLiveRadio": True,
        })
    return out
