#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
StremMusic — backend (FastAPI + yt-dlp + ytmusicapi)

Variáveis de ambiente (todas opcionais):
  YT_PROXY=http://usuario:senha@host:porta   → sair por um proxy
  YT_CLIENTS=android_vr,tv                   → sobrescreve a ordem de clients do yt-dlp
  FORCE_IPV4=1                               → força IPv4
  USE_COOKIES=1 (com cookies.txt na pasta)   → usa cookies do navegador
  AUTO_UPDATE_YTDLP=1                        → atualiza o yt-dlp automaticamente ao iniciar
  ALLOWED_HOSTS=meu.dominio.com,outro.com    → Hosts extras aceitos de clientes locais (proxy reverso na mesma máquina)
  STREAM_EXTRACT_MAX=10                      → extrações simultâneas no /api/stream (excedente: 503 + Retry-After)
  RADIO_STREAMS_MAX=8                        → rádios ao vivo simultâneas pelo proxy
  WS_MAX_PER_IP=20                           → conexões /ws simultâneas por IP

A aba "Config" do app grava settings.json na pasta do app (cache local + limite,
clients em paralelo, timeout por onda, IPv4, cookies, qualidade dos MP3) — as
variáveis de ambiente acima valem só como padrão inicial.

Playlist do YouTube/YT Music: cola o link (?list=…) na busca ou na aba Playlists
para importar/adicionar; "Baixar tudo" cria downloads/playlists/<nome>/ e pré-baixa
as próximas faixas no cache para a leitura sequencial não engasgar.
"""
import os, sys, json, re, uuid, shutil, socket, sqlite3, time, threading, subprocess, datetime, random, secrets, ipaddress, html, logging

logger = logging.getLogger("stremmusic")

# Garante que o console Windows nunca quebre em cp1252 com emojis ou caracteres especiais
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    # No Windows, quando o cliente (navegador/celular) cancela o stream de áudio
    # ou pula de faixa no meio do buffering, o Winsock dispara WSAECONNRESET (10054).
    # O asyncio padrão tenta chamar sock.shutdown() no socket já resetado e emite
    # um traceback inócuo no console. O tratamento abaixo silencia esse erro esperado.
    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport
        _orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

        def _quiet_call_connection_lost(self, exc):
            try:
                _orig_call_connection_lost(self, exc)
            except (ConnectionResetError, OSError):
                try:
                    if self._sock is not None:
                        self._sock.close()
                        self._sock = None
                    self._called_connection_lost = True
                except Exception:
                    pass

        _ProactorBasePipeTransport._call_connection_lost = _quiet_call_connection_lost
    except Exception:
        pass
import asyncio
import importlib
import urllib.parse
import collections
import concurrent.futures as cf
from contextlib import contextmanager
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from fastapi import (FastAPI, HTTPException, Query, Request, UploadFile, File,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import (HTMLResponse, FileResponse, StreamingResponse,
                               Response, RedirectResponse)
from starlette.concurrency import run_in_threadpool
from ytmusicapi import YTMusic

# ---- yt-dlp + plugin de PO Token: carga ÚNICA, à prova de corrida ----
# O loader de plugins do yt-dlp re-executa os módulos de plugin a cada
# YoutubeDL() criado, SEM trava — com as nossas extrações em paralelo, uma
# thread via o namespace do plugin PELA METADE da re-execução de outra e
# explodia "ImportError: cannot import name 'BgUtilPTPBase'" (reproduzido
# com 8 threads concorrentes). Solução: desligamos o auto-loader
# (YTDLP_NO_PLUGINS) e importamos o plugin UMA VEZ, aqui, sem concorrência —
# o registro dele é global e vale para todas as instâncias do processo.
os.environ["YTDLP_NO_PLUGINS"] = "1"
import yt_dlp

def _load_pot_plugin_once():
    for mod in ("yt_dlp_plugins.extractor.getpot_bgutil",
                "yt_dlp_plugins.extractor.getpot_bgutil_script",
                "yt_dlp_plugins.extractor.getpot_bgutil_http"):
        try:
            importlib.import_module(mod)
        except Exception:
            return False
    return True

_POT_PLUGIN_OK = _load_pot_plugin_once()

# ---- Servidor PO Token persistente (modo HTTP do bgutil, porta 4416) ----
# No modo script, cada token spawna um subprocesso Deno: sob extrações
# concorrentes isso vira "timeout (todas as ondas)" em cascata. No modo
# servidor, o Deno fica RODANDO com cache de token entre vídeos/processos —
# medido nesta máquina: 10,2s para resolver a 1ª faixa contra 16,2s sem ele.
# O provedor bgutil:http do plugin já procura 127.0.0.1:4416 sozinho.
def _resolve_bgutil_dir() -> Path:
    for cand in (
        Path.home() / "bgutil-ytdlp-pot-provider" / "server",
        Path("/opt/bgutil-ytdlp-pot-provider/server"),
        Path("/root/bgutil-ytdlp-pot-provider/server"),
    ):
        if (cand / "src" / "main.ts").is_file():
            return cand
    return Path.home() / "bgutil-ytdlp-pot-provider" / "server"

BGUTIL_SERVER_DIR = _resolve_bgutil_dir()
_BGUTIL_SERVER_OK = False

def _bgutil_ping() -> bool:
    try:
        return requests.get("http://127.0.0.1:4416/ping", timeout=2).ok
    except Exception:
        return False

def _start_bgutil_server() -> bool:
    if _bgutil_ping():
        return True
    if not (BGUTIL_SERVER_DIR / "src" / "main.ts").is_file():
        return False
    deno = shutil.which("deno")
    if not deno:
        return False
    try:
        subprocess.Popen(
            [deno, "run", "--allow-env", "--allow-net", "--allow-ffi=.",
             "--allow-read=.", "src/main.ts"],
            cwd=str(BGUTIL_SERVER_DIR),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return False
    for _ in range(60):            # 1º boot compila (~50s); depois é instantâneo
        if _bgutil_ping():
            return True
        time.sleep(1.5)
    return False

def _bgutil_boot():
    global _BGUTIL_SERVER_OK
    _BGUTIL_SERVER_OK = _start_bgutil_server()
    if _BGUTIL_SERVER_OK:
        print("  🔑 servidor PO Token persistente em :4416 ✓ (tokens com cache entre vídeos)")
    else:
        print("  🔑 PO Token em modo script (fallback — sem o servidor HTTP em :4416)")

if _POT_PLUGIN_OK:
    threading.Thread(target=_bgutil_boot, daemon=True).start()

BASE = Path(__file__).parent
# ---- Dados separados do código (para servidor/container) ----
# Sem DATA_DIR, tudo continua onde sempre foi (a pasta do app) — nada muda para
# quem já usa. Com DATA_DIR=/data, o BANCO, as configurações, o cache e os
# downloads vão para lá, e a pasta do código pode ser somente-leitura (imagem de
# container, /opt protegido, volume persistente).
DATA = Path(os.environ.get("DATA_DIR") or BASE).expanduser()
try:
    DATA.mkdir(parents=True, exist_ok=True)
except Exception:
    DATA = BASE
# metrolist.db mantém o nome antigo DE PROPÓSITO: é o banco com favoritos/playlists
# que o usuário já tem — trocar o nome perderia os dados dele.
DB = DATA / "metrolist.db"
DL_DIR = DATA / "downloads"
DL_DIR.mkdir(parents=True, exist_ok=True)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# ---------- Rede: IPv4 por padrão nas sessões internas ----------
# Diagnóstico real (out/2026): em rede dual-stack com IPv6 quebrado, o TCP
# connect para music.youtube.com fica pendurado ~2 MINUTOS antes de cair pro
# IPv4 — a busca chegou a levar 170s (aparecia como "Busca falhou ()" vazio,
# porque o timeout estourava antes). Forçar IPv4 nas sessões internas elimina
# o stall. Escape hatch: ALLOW_IPV6=1 volta ao comportamento dual-stack.
_ALLOW_IPV6 = os.environ.get("ALLOW_IPV6") == "1"

class _TimeoutSession(requests.Session):
    """Nenhuma chamada interna sem timeout: pendurar é pior que falhar."""
    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(*args, **kwargs)

def _mount_ipv4(s: requests.Session) -> requests.Session:
    if not _ALLOW_IPV6:
        import urllib3
        def _v4_adapter(pools=8, maxsize=32):
            a = HTTPAdapter(pool_connections=pools, pool_maxsize=maxsize)
            # source_address "0.0.0.0" (AF_INET): os sockets abrem só em IPv4
            a.poolmanager = urllib3.PoolManager(num_pools=pools, maxsize=maxsize,
                                                source_address=("0.0.0.0", 0))
            return a
        s.mount("https://", _v4_adapter())
        s.mount("http://", _v4_adapter(maxsize=16))
    return s

# ---------- Índice de downloads (video_id → arquivo baixado) ----------
# Ideia estilo Koel/Navidrome: música baixada é BIBLIOTECA LOCAL, não cache.
# O índice permite o /api/stream servir o MP3 direto do disco (sem YouTube,
# sem gastar cache) e a aba Downloads oferecer "Tocar" em cada arquivo.
_DL_INDEX_FILE = DL_DIR / ".index.json"
_dl_index: dict[str, dict] = {}
_dl_index_lock = threading.RLock()

def _dl_index_load():
    with _dl_index_lock:
        if _dl_index:
            return _dl_index
        try:
            d = json.loads(_DL_INDEX_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                _dl_index.update(d)
        except Exception:
            pass
        return _dl_index

def _dl_index_save():
    try:
        tmp = DL_DIR / f".index.{uuid.uuid4().hex[:6]}.tmp"
        tmp.write_text(json.dumps(_dl_index, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _DL_INDEX_FILE)
    except Exception as e:
        print(f"⚠️ índice de downloads não salvou: {e}")

def _dl_index_add(video_id: str, path: Path):
    if not VID_RE.match(video_id or ""):
        return
    with _dl_index_lock:
        _dl_index_load()
        try:
            rel = str(path.resolve().relative_to(DATA.resolve()))
        except Exception:
            return
        if _dl_index.get(video_id, {}).get("file") == rel:
            return
        _dl_index[video_id] = {"file": rel, "added": time.time()}
        _dl_index_save()

def _dl_index_get(video_id: str):
    with _dl_index_lock:
        rec = _dl_index_load().get(video_id)
        if not rec:
            return None
        p = (DATA / rec["file"]).resolve()
    try:
        in_dl = p == DL_DIR.resolve() or DL_DIR.resolve() in p.parents
    except Exception:
        return None
    return p if (in_dl and p.is_file() and p.stat().st_size > 0) else None

YT_PROXY = os.environ.get("YT_PROXY")                      # ex: http://usuario:senha@host:porta
FORCE_IPV4 = os.environ.get("FORCE_IPV4") == "1"
USE_COOKIES = os.environ.get("USE_COOKIES") == "1"
COOKIES_FILE = DATA / "cookies.txt"
AUTO_UPDATE_YTDLP = os.environ.get("AUTO_UPDATE_YTDLP") == "1"

app = FastAPI(title="StremMusic")   # cedo: TODAS as rotas abaixo se registram aqui

# ---------- Acesso opcional por token (APP_TOKEN) ----------
# Sem APP_TOKEN definido, tudo funciona como sempre (rede local/confiança).
# Com APP_TOKEN=uma_senha_longa no ambiente, TODA rota /api/* passa a exigir o
# token (cookie sm_token definido pelo próprio frontend, ?token=… ou Bearer).
APP_TOKEN = os.environ.get("APP_TOKEN", "").strip()

def _tok_ok(tok: str) -> bool:
    try:
        return secrets.compare_digest(str(tok or ""), APP_TOKEN)
    except Exception:
        return False

@app.middleware("http")
async def _auth_guard(request: Request, call_next):
    if APP_TOKEN:
        p = request.url.path
        # /api/* E /downloads/* (os arquivos baixados também são conteúdo privado:
        # antes só a API era protegida e, num servidor público, qualquer um com o
        # link levava o MP3). O frontend manda o token pelo cookie sm_token (path=/),
        # então os links de "Salvar" continuam funcionando normalmente.
        protegido = (p.startswith("/api/") and p != "/api/auth/check") or p.startswith("/downloads/")
        if protegido:
            tok = (request.query_params.get("token")
                   or request.cookies.get("sm_token")
                   or (request.headers.get("authorization") or "").removeprefix("Bearer ")
                   ).strip()
            if not _tok_ok(tok):
                return Response('{"detail":"token de acesso inválido"}',
                                status_code=401, media_type="application/json")
    return await call_next(request)

@app.get("/api/auth/check")
def auth_check(request: Request):
    if not APP_TOKEN:
        return {"required": False, "ok": True}
    tok = (request.cookies.get("sm_token")
           or (request.headers.get("authorization") or "").removeprefix("Bearer ")).strip()
    return {"required": True, "ok": _tok_ok(tok)}

# ---------- Pareamento por QR + fechadura do servidor (portado da v2.1) ----------
# O dono abre o PAINEL só no PC (localhost): vê os IPs da rede, o QR pro celular
# escanear (abre o app já conectado, com a chave ?sk=) e a FECHADURA — quando
# ligada, quem não tem a chave recebe a página de bloqueio. O painel nunca
# atravessa a rede: pedidos de fora levam 403. É o modo "amigável" de travar o
# servidor; o APP_TOKEN (acima) é o modo "paranoico" por variável de ambiente.
# Os dois podem coexistir.

def _pair_key() -> str:
    k = str(SETTINGS.get("pair_key") or "")
    if not k:
        k = secrets.token_urlsafe(9)
        SETTINGS["pair_key"] = k
        _save_settings()
    return k

def _safe_eq(a: str, b: str) -> bool:
    try:
        return secrets.compare_digest(str(a), str(b))
    except Exception:
        return False

def _candidate_ips() -> list:
    ips, seen = [], set()

    def add(ip):
        if ip and ip not in seen and not ip.startswith("127.") \
                and re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
            seen.add(ip)
            ips.append(ip)

    try:  # IP da rota padrão (o "principal") — UDP connect não envia pacote
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:  # demais interfaces (Tailscale 100.x, segunda placa etc.)
        if os.name == "nt":
            out = subprocess.run(["ipconfig"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=5).stdout
        else:
            try:
                out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=5).stdout
            except Exception:
                out = subprocess.run(["ifconfig"], capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=5).stdout
        for m in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", out):
            add(m)
    except Exception:
        pass
    ips.sort(key=lambda ip: 1 if ip.startswith("100.") else 0)  # Tailscale por último
    return ips

_ips_cache: tuple[float, list] = (0.0, [])

def _candidate_ips_cached(ttl: float = 30.0) -> list:
    """O painel chamava _candidate_ips() 2x por abertura (2 `ipconfig` de até 5s). Agora 1x e com cache."""
    global _ips_cache
    ts, ips = _ips_cache
    if ips and time.time() - ts < ttl:
        return ips
    ips = _candidate_ips()
    _ips_cache = (time.time(), ips)
    return ips

# ---------- Cloudflare Quick Tunnel (acesso seguro HTTPS na rua sem abrir portas) ----------
_CF_TUNNEL_PROC: subprocess.Popen | None = None
_CF_TUNNEL_URL: str | None = None
_CF_TUNNEL_STATUS: str = "desligado"
_CF_TUNNEL_GEN: int = 0
_CF_TUNNEL_LOCK = threading.Lock()

def _cloudflared_binary_name() -> str:
    return "cloudflared.exe" if os.name == "nt" else "cloudflared"

# Versão FIXA + SHA-256 (digest publicado pelo GitHub para cada asset). Antes baixava
# `releases/latest` e executava sem conferir nada: um release ruim entrava no próximo arranque.
# Para atualizar: troque a versão e os hashes (gh api repos/cloudflare/cloudflared/releases/tags/<versão>).
_CLOUDFLARED_VERSION = "2026.12.1"
_CLOUDFLARED_SHA256 = {
    "cloudflared-windows-amd64.exe": "a2d069c637a199e208a83fc38247ae7cccd128d90d2335ed74f31224cb83db3b",
    "cloudflared-windows-386.exe": "a0ced322915f9daf6ec94d17c0873ee1b50a02a1f5a78768231bb0fdf7e0e34e",
    "cloudflared-linux-amd64": "0b11d07d65a43a66da5f9a883a8defe8aa5da0d69b4cfcf461601cd32cbf7657",
    "cloudflared-linux-arm64": "b577984c074b37547753266775915340caf31b43893d26f62093bec172b89ae9",
    "cloudflared-linux-arm": "9abbc69b4a2474653c057f92f03ab2cb02e026ceb85231cba2461877290225e1",
}

def _cloudflared_asset_name() -> str | None:
    import platform
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "windows":
        return "cloudflared-windows-amd64.exe" if any(k in mach for k in ("64", "amd64", "x86_64")) \
            else "cloudflared-windows-386.exe"
    if sys_name == "linux":
        if "aarch64" in mach or "arm64" in mach:
            return "cloudflared-linux-arm64"
        if "arm" in mach:
            return "cloudflared-linux-arm"
        return "cloudflared-linux-amd64"
    return None          # macOS vem em .tgz: instale com `brew install cloudflared` (o app acha no PATH)

def _cloudflared_download_url() -> str | None:
    asset = _cloudflared_asset_name()
    if not asset or asset not in _CLOUDFLARED_SHA256:
        return None
    return f"https://github.com/cloudflare/cloudflared/releases/download/{_CLOUDFLARED_VERSION}/{asset}"

def _find_cloudflared() -> Path | None:
    w = shutil.which("cloudflared")
    if w:
        return Path(w)
    bin_name = _cloudflared_binary_name()
    for cand in (DATA / "bin" / bin_name, BASE / "bin" / bin_name, BASE / bin_name):
        if cand.is_file():
            return cand
    return None

def _ensure_cloudflared() -> Path | None:
    found = _find_cloudflared()
    if found:
        return found
    url = _cloudflared_download_url()
    if not url:
        return None
    dest_dir = DATA / "bin"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / _cloudflared_binary_name()
    part = dest_dir / f".{uuid.uuid4().hex[:6]}.cftmp"
    print(f"  ☁️  Baixando Cloudflare Tunnel {_CLOUDFLARED_VERSION} ({_cloudflared_binary_name()})...")
    try:
        import hashlib
        r = requests.get(url, stream=True, timeout=30)
        if not r.ok:
            return None
        h = hashlib.sha256()
        with open(part, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    h.update(chunk)
                    f.write(chunk)
        if h.hexdigest() != _CLOUDFLARED_SHA256.get(_cloudflared_asset_name() or "", ""):
            part.unlink(missing_ok=True)
            print("  ❌ cloudflared baixado NÃO confere com o SHA-256 esperado — descartado, não será executado.")
            return None
        part.replace(dest)
        if os.name != "nt":
            dest.chmod(0o755)
        print("  ☁️  Cloudflare Tunnel baixado com sucesso! ✓")
        return dest
    except Exception as e:
        part.unlink(missing_ok=True)
        print(f"  ⚠️ Falha ao baixar Cloudflare Tunnel: {e}")
        return None

def _cf_is_active() -> bool:
    proc = _CF_TUNNEL_PROC
    if proc is not None and proc.poll() is None:
        return True
    return _CF_TUNNEL_STATUS == "conectando"


_CF_PID_FILE = DATA / ".cloudflared.pid"
_cf_job_handle = None

def _bind_child_lifetime(proc) -> None:
    """Faz o filho morrer junto com o app, mesmo se o app for morto à força.

    O `atexit` não roda ao fechar o console, matar o processo ou cair a luz — e o
    cloudflared ficava órfão, mantendo a URL pública viva. No Windows o filho vai
    para um Job Object com KILL_ON_JOB_CLOSE (o SO fecha o job quando o app morre);
    no Linux o prctl(PDEATHSIG) é pedido no próprio Popen (ver _spawn_kwargs)."""
    global _cf_job_handle
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

        if _cf_job_handle is None:
            class _Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class _Io(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class _Ext(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _Ext()
            info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return
            _cf_job_handle = job
        k32.AssignProcessToJobObject(_cf_job_handle, wintypes.HANDLE(int(proc._handle)))
    except Exception as e:
        logger.debug("job object indisponível: %s", e)

def _spawn_kwargs() -> dict:
    """Linux: o kernel manda SIGTERM ao filho se o app morrer (PR_SET_PDEATHSIG)."""
    if not sys.platform.startswith("linux"):
        return {}
    def _pdeathsig():
        try:
            import ctypes, signal
            ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
        except Exception:
            pass
    return {"preexec_fn": _pdeathsig}

def _pid_is_cloudflared(pid: int) -> bool:
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        else:
            out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                                 capture_output=True, text=True, timeout=5).stdout
        return "cloudflared" in out.lower()
    except Exception:
        return False

def _reap_stale_cloudflared() -> None:
    """Encerra o cloudflared que uma execução anterior deixou rodando (PID gravado em
    DATA/.cloudflared.pid). Só mata se o PID ainda for mesmo um cloudflared."""
    try:
        pid = int(_CF_PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return
    _CF_PID_FILE.unlink(missing_ok=True)
    if pid <= 0 or pid == os.getpid() or not _pid_is_cloudflared(pid):
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 15)
        print(f"  🧹 cloudflared órfão da execução anterior encerrado (PID {pid})")
    except Exception:
        pass

def _lock_for_tunnel() -> None:
    """Túnel = servidor alcançável pela internet. Liga a fechadura (só quem pareou
    pelo QR entra) em vez de deixar qualquer dono da URL usar o PC como convidado.
    O dono ainda pode destrancar de propósito no painel."""
    if not SETTINGS.get("pairing_required"):
        SETTINGS["pairing_required"] = True
        _save_settings()
        print("  🔒 Fechadura LIGADA automaticamente: o túnel expõe o servidor à internet "
              "(só quem escaneou o QR entra).")

def _start_cloudflared_tunnel(port: int = 8787):
    global _CF_TUNNEL_PROC, _CF_TUNNEL_URL, _CF_TUNNEL_STATUS, _CF_TUNNEL_GEN
    with _CF_TUNNEL_LOCK:
        if _cf_is_active():
            return _CF_TUNNEL_URL
        _CF_TUNNEL_GEN += 1
        my_gen = _CF_TUNNEL_GEN
        _CF_TUNNEL_URL = None
        _CF_TUNNEL_STATUS = "conectando"
    _lock_for_tunnel()
    _reap_stale_cloudflared()

    def _run_attempt(bin_path: Path, protocol: str | None) -> tuple[bool, str]:
        global _CF_TUNNEL_PROC, _CF_TUNNEL_URL, _CF_TUNNEL_STATUS
        cmd = [str(bin_path), "tunnel", "--no-autoupdate"]
        if protocol:
            cmd.extend(["--protocol", protocol])
        cmd.extend(["--url", f"http://127.0.0.1:{port}"])
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        url_announced = False
        last_err = ""
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
                **_spawn_kwargs(),
            )
            _bind_child_lifetime(proc)
            with _CF_TUNNEL_LOCK:
                if my_gen != _CF_TUNNEL_GEN:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    return (False, "cancelado")
                _CF_TUNNEL_PROC = proc
                try:
                    _CF_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
                except Exception:
                    pass

            for line in iter(proc.stdout.readline, ""):
                if my_gen != _CF_TUNNEL_GEN:
                    break
                low = line.lower()
                if " err " in low or "error" in low or "failed" in low or "429" in low:
                    clean_err = line.strip()
                    if clean_err:
                        last_err = clean_err
                if not url_announced:
                    m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                    if m:
                        url_announced = True
                        url = m.group(0)
                        with _CF_TUNNEL_LOCK:
                            if my_gen == _CF_TUNNEL_GEN:
                                _CF_TUNNEL_URL = url
                                _CF_TUNNEL_STATUS = "ativo"
                        k = _pair_key()
                        full_link = f"{url}/?sk={k}"
                        print(f"\n  ☁️  TÚNEL CLOUDFLARE ATIVO! ({protocol or 'auto'})")
                        print(f"     Acesso mundial (4G/5G com HTTPS): {full_link}")
                        print("     📷 Escaneie no celular para ouvir na rua ou instalar como PWA:\n")
                        try:
                            import qrcode
                            qr = qrcode.QRCode(border=1)
                            qr.add_data(full_link)
                            qr.print_ascii(invert=True)
                        except Exception:
                            pass

            rc = proc.wait()
            if not url_announced and my_gen == _CF_TUNNEL_GEN:
                return (False, last_err or f"cloudflared encerrou (código {rc})")
            return (url_announced, last_err)
        except Exception as e:
            return (False, str(e))
        finally:
            try:
                if proc and proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            with _CF_TUNNEL_LOCK:
                if _CF_TUNNEL_PROC is proc:
                    _CF_TUNNEL_PROC = None
                    _CF_PID_FILE.unlink(missing_ok=True)

    def _worker():
        global _CF_TUNNEL_URL, _CF_TUNNEL_STATUS
        bin_path = _ensure_cloudflared()
        if not bin_path or not bin_path.is_file():
            with _CF_TUNNEL_LOCK:
                if my_gen == _CF_TUNNEL_GEN:
                    _CF_TUNNEL_STATUS = "erro: binário cloudflared não disponível"
            return

        ok, err_msg = _run_attempt(bin_path, None)
        if not ok and my_gen == _CF_TUNNEL_GEN:
            print(f"  ⚠️ Túnel Cloudflare falhou em modo auto ({err_msg or 'sem URL'}); tentando HTTP/2 (TCP 443)...")
            ok, err_msg = _run_attempt(bin_path, "http2")

        with _CF_TUNNEL_LOCK:
            if my_gen == _CF_TUNNEL_GEN:
                _CF_TUNNEL_URL = None
                if not ok and err_msg and err_msg != "cancelado":
                    _CF_TUNNEL_STATUS = f"erro: {err_msg[:140]}"
                    print(f"  ❌ Túnel Cloudflare indisponível: {err_msg[:180]}")
                else:
                    _CF_TUNNEL_STATUS = "desligado"

    threading.Thread(target=_worker, daemon=True).start()


def _stop_cloudflared_tunnel():
    global _CF_TUNNEL_PROC, _CF_TUNNEL_URL, _CF_TUNNEL_STATUS, _CF_TUNNEL_GEN
    with _CF_TUNNEL_LOCK:
        _CF_TUNNEL_GEN += 1
        proc = _CF_TUNNEL_PROC
        _CF_TUNNEL_PROC = None
        _CF_TUNNEL_URL = None
        _CF_TUNNEL_STATUS = "desligado"
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        _CF_PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass

import atexit
atexit.register(_stop_cloudflared_tunnel)


from pwa_assets import _LOCKED_HTML, _PAINEL_CSS, _EMBEDDED_ASSETS
from painel_ui import qr_svg as _qr_svg, render_painel_html

_last_seen_mem: dict[int, float] = {}
_last_seen_lock = threading.Lock()
_LAST_SEEN_TTL = 60.0

def _touch_last_seen(con, uid: int):
    now = time.time()
    with _last_seen_lock:
        if now - _last_seen_mem.get(uid, 0.0) < _LAST_SEEN_TTL:
            return
        _last_seen_mem[uid] = now
    try:
        con.execute("UPDATE users SET last_seen=CURRENT_TIMESTAMP WHERE id=?", (uid,))
    except Exception:
        pass

def _get_user_by_token(token: str) -> dict | None:
    """Busca o perfil do usuário pelo seu token exclusivo de login/QR."""
    if not token:
        return None
    token = str(token).strip()
    with db() as con:
        r = con.execute("SELECT id, name, token, is_admin FROM users WHERE token=?", (token,)).fetchone()
        if r:
            _touch_last_seen(con, int(r["id"]))
            return dict(r)
        if _safe_eq(token, _pair_key()):
            r1 = con.execute("SELECT id, name, token, is_admin FROM users WHERE id=1").fetchone()
            if r1:
                return dict(r1)
    return None

def _current_user(request: Request) -> dict:
    """Retorna o perfil do usuário atual autenticado na requisição (ou Admin apenas no localhost)."""
    u = getattr(request.state, "user", None)
    if isinstance(u, dict) and u.get("id") is not None:
        return u
    token = request.query_params.get("sk") or request.cookies.get("sk")
    if token:
        found = _get_user_by_token(token)
        if found:
            request.state.user = found
            return found
    is_local = getattr(request.state, "is_local", None)
    if is_local is None:
        is_local = _is_local_client(_resolve_client_ip(request))
    if not is_local:
        guest = {"id": 0, "name": "Convidado", "token": "", "is_admin": 0}
        request.state.user = guest
        return guest
    with db() as con:
        r = con.execute("SELECT id, name, token, is_admin FROM users ORDER BY id ASC LIMIT 1").fetchone()
        if r:
            found = dict(r)
            request.state.user = found
            return found
    return {"id": 1, "name": "Principal (Admin)", "token": _pair_key(), "is_admin": 1}

def _require_admin(request: Request) -> dict:
    u = _current_user(request)
    if not u.get("is_admin"):
        raise HTTPException(403, "Apenas o administrador pode realizar esta ação")
    return u

def _require_playlist_owner(con, pid: int, u: dict, allow_admin: bool = False):
    pl = con.execute("SELECT * FROM local_playlists WHERE id=?", (pid,)).fetchone()
    if not pl:
        raise HTTPException(404, "Playlist não encontrada")
    if pl["user_id"] != u["id"] and not (allow_admin and u.get("is_admin")):
        raise HTTPException(403, "Acesso negado: esta playlist pertence a outro usuário")
    return pl

def _resolve_guard_user(sk_param: str | None, sk_cookie: str | None, local: bool):
    matched_user = None
    if sk_param:
        matched_user = _get_user_by_token(sk_param)
    elif sk_cookie:
        matched_user = _get_user_by_token(sk_cookie)
    effective_user = matched_user
    if effective_user is None and local:
        with db() as con:
            r1 = con.execute("SELECT id, name, token, is_admin FROM users ORDER BY id ASC LIMIT 1").fetchone()
            if r1:
                effective_user = dict(r1)
    return matched_user, effective_user

_PUBLIC_PWA_PATHS = {
    "/manifest.webmanifest", "/sw.js", "/favicon.ico",
    "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png",
    "/static/app.css", "/static/app.js", "/static/audio_pro.js", "/static/ws_remote.js", "/static/discover.js",
}

_LOCAL_HOSTS = ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")
_TRUSTED_PROXY_HOSTS = (
    set(_LOCAL_HOSTS)
    | {"testclient"}
    | {h.strip() for h in os.environ.get("TRUSTED_PROXIES", "").split(",") if h.strip()}
)

def _is_local_client(client: str) -> bool:
    return client in _LOCAL_HOSTS or client == "testclient"

# ---- Host/Origin: "veio de localhost" só vale como admin se a requisição for de fato nossa ----
# Uma página qualquer aberta no navegador do dono consegue falar com 127.0.0.1:8787
# (fetch/WebSocket cross-site, ou DNS rebinding com Host de outro domínio). Para clientes
# locais exigimos: Host = localhost / IP / nome da máquina / ALLOWED_HOSTS, e, quando o
# navegador manda Origin (POST/PUT/DELETE e WebSocket), Origin == Host (mesma origem).
# Clientes remotos não passam por aqui: eles dependem do token/cookie (SameSite=Lax).
_ALLOWED_HOSTS = (
    {"localhost", "testserver"}
    | {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
)
try:
    _ALLOWED_HOSTS.add(socket.gethostname().strip().lower())
except Exception:
    pass

def _host_name_only(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if h.startswith("["):                       # [::1]:8787
        return h[1:h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h

def _host_allowed(host_header: str) -> bool:
    name = _host_name_only(host_header)
    if not name or name in _ALLOWED_HOSTS or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)              # IP literal não é alvo de DNS rebinding
        return True
    except ValueError:
        return False

def _origin_matches_host(origin: str | None, host_header: str) -> bool:
    if not origin:
        return True                             # cliente não-navegador (curl, app) não manda Origin
    o = origin.strip().lower()
    if o == "null":
        return False                            # file:// e iframes isolados
    return urllib.parse.urlparse(o).netloc == (host_header or "").strip().lower()

def _apply_sec_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp

_rl_lock = threading.Lock()
_rl_hits: dict[tuple[str, str], list[float]] = {}
_RATE_LIMITS: dict[str, tuple[int, float]] = {
    "search": (40, 60.0),
    "ytplaylist": (20, 60.0),
    "stream": (90, 60.0),
    "download": (30, 60.0),
    "radio": (20, 60.0),
    "resolve": (60, 60.0),
}

def _check_rate_limit(request: Request, bucket: str):
    max_req, window_s = _RATE_LIMITS.get(bucket, (60, 60.0))
    ip = _resolve_client_ip(request) or "unknown"
    now = time.time()
    cutoff = now - window_s
    key = (ip, bucket)
    with _rl_lock:
        if len(_rl_hits) > 2000:
            for k in list(_rl_hits):
                arr = [t for t in _rl_hits[k] if t > now - 60.0]
                if arr:
                    _rl_hits[k] = arr
                else:
                    _rl_hits.pop(k, None)
        arr = [t for t in _rl_hits.get(key, ()) if t > cutoff]
        if len(arr) >= max_req:
            _rl_hits[key] = arr
            raise HTTPException(429, "Muitas requisições em pouco tempo — aguarde alguns segundos.")
        arr.append(now)
        _rl_hits[key] = arr

# ---- Tetos de concorrência (as rotas `def` compartilham ~40 threads do AnyIO) ----
_EXTRACT_MAX = max(2, int(os.environ.get("STREAM_EXTRACT_MAX", "10") or 10))
_extract_gate = threading.BoundedSemaphore(_EXTRACT_MAX)               # /api/stream (extração real)
_resolve_gate = threading.BoundedSemaphore(1)   # /api/resolve: 1 por vez (extrações em paralelo estouram o tempo)
_radio_gate = threading.BoundedSemaphore(max(2, int(os.environ.get("RADIO_STREAMS_MAX", "8") or 8)))

def _acquire_extract_gate(wait: float = 15.0):
    if not _extract_gate.acquire(timeout=wait):
        raise HTTPException(503, "Servidor ocupado preparando outras faixas. Tente de novo em instantes.",
                            headers={"Retry-After": "3"})
    return _extract_gate

def _resolve_client_ip(request: Request) -> str:
    """Resolve o IP real confiando em cabeçalhos de proxy só quando o peer é confiável."""
    peer = (request.client.host if request.client else "") or ""
    if peer not in _TRUSTED_PROXY_HOSTS:
        return peer
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for hop in reversed(parts):
            if hop not in _TRUSTED_PROXY_HOSTS:
                return hop
        if parts:
            return parts[0]
    return peer

@app.middleware("http")
async def _pair_guard(request: Request, call_next):
    path = request.url.path
    client = _resolve_client_ip(request)
    local = _is_local_client(client)
    request.state.is_local = local
    if local:
        host_hdr = request.headers.get("host") or ""
        if not _host_allowed(host_hdr):
            return _apply_sec_headers(Response(
                "Host não permitido. Acesse por localhost, pelo IP da máquina ou defina ALLOWED_HOSTS.",
                status_code=403, media_type="text/plain; charset=utf-8"))
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _origin_matches_host(
                request.headers.get("origin"), host_hdr):
            return _apply_sec_headers(Response("Origem não permitida.", status_code=403,
                                               media_type="text/plain; charset=utf-8"))
    if path == "/painel" or path.startswith("/painel/"):
        if not local:  # painel é coisa do dono: nunca atravessa a rede
            return _apply_sec_headers(Response("Painel disponível só no PC do dono (localhost).",
                            status_code=403, media_type="text/plain; charset=utf-8"))
        return _apply_sec_headers(await call_next(request))
    # Identifica o perfil do usuário por token de link (?sk=...) ou cookie fora do event loop
    sk_param = request.query_params.get("sk")
    sk_cookie = request.cookies.get("sk")
    matched_user, effective_user = await run_in_threadpool(_resolve_guard_user, sk_param, sk_cookie, local)

    if effective_user:
        request.state.user = effective_user

    # Verificação de bloqueio se a fechadura estiver ativada
    if not (path in _PUBLIC_PWA_PATHS or not SETTINGS.get("pairing_required") or local):
        if not getattr(request.state, "user", None):
            return _apply_sec_headers(HTMLResponse(_LOCKED_HTML, status_code=403))

    resp = await call_next(request)

    # Grava o cookie se o usuário veio por link com token (?sk=...)
    if sk_param and matched_user:
        try:
            peer = (request.client.host if request.client else "") or ""
            xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() if peer in _TRUSTED_PROXY_HOSTS else ""
            is_https = (request.url.scheme == "https") or (xfp == "https")
            resp.set_cookie("sk", matched_user["token"], max_age=60 * 60 * 24 * 365,
                            samesite="lax", httponly=True, secure=is_https)
        except Exception:
            pass

    return _apply_sec_headers(resp)

# ---------- WebSocket Hub (Controle Remoto PC ↔ Celular & Progresso ao Vivo) ----------
def _resolve_ws_ip(ws: WebSocket) -> str:
    peer = (ws.client.host if ws.client else "") or ""
    if peer not in _TRUSTED_PROXY_HOSTS:
        return peer
    cf_ip = (ws.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (ws.headers.get("x-forwarded-for") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for hop in reversed(parts):
            if hop not in _TRUSTED_PROXY_HOSTS:
                return hop
        if parts:
            return parts[0]
    return peer

_WS_ALLOWED_ACTIONS = {"toggle", "play", "pause", "next", "prev", "seek", "volume", "playTrack"}
# Limites do /ws (antes: nenhum — convidado criava salas e mandava mensagens sem teto).
_WS_MAX_PER_IP = max(2, int(os.environ.get("WS_MAX_PER_IP", "20") or 20))
_WS_MAX_ROOMS = 200
_WS_MSG_BURST, _WS_MSG_RATE = 40.0, 20.0        # token bucket por conexão: rajada de 40, 20 msgs/s
_WS_MAX_BAD_JOINS = 8                           # códigos de sala errados antes de derrubar a conexão
_ws_ip_conns: dict[str, int] = {}
_ws_ip_lock = threading.Lock()

def _ws_ip_acquire(ip: str) -> bool:
    with _ws_ip_lock:
        n = _ws_ip_conns.get(ip, 0)
        if n >= _WS_MAX_PER_IP:
            return False
        _ws_ip_conns[ip] = n + 1
        return True

def _ws_ip_release(ip: str) -> None:
    with _ws_ip_lock:
        n = _ws_ip_conns.get(ip, 0) - 1
        if n > 0:
            _ws_ip_conns[ip] = n
        else:
            _ws_ip_conns.pop(ip, None)
_ws_loop: asyncio.AbstractEventLoop | None = None

class _WsHub:
    def __init__(self):
        self.rooms: dict[int, dict[str, dict]] = {}
        self.room_active: dict[int, str] = {}
        self.together: dict[str, dict] = {}
        self.client_room: dict[str, str] = {}

    def _lt_snapshot(self, code: str) -> dict | None:
        rm = self.together.get(code)
        if not rm:
            return None
        return {
            "code": rm["code"],
            "hostId": rm["host_id"],
            "hostName": rm["host_name"],
            "members": [{"id": m["id"], "name": m["name"], "isHost": m["id"] == rm["host_id"]} for m in rm["members"].values()],
            "state": rm.get("state"),
        }

    async def lt_broadcast(self, code: str, payload: dict, exclude_id: str | None = None):
        rm = self.together.get(code)
        if not rm:
            return
        dead = []
        for mid, m in list(rm["members"].items()):
            if exclude_id and mid == exclude_id:
                continue
            ok = await self.send_one(m["ws"], payload)
            if not ok:
                dead.append(mid)
        for mid in dead:
            rm["members"].pop(mid, None)
            self.client_room.pop(mid, None)

    async def lt_leave(self, cid: str):
        code = self.client_room.pop(cid, None)
        if not code:
            return
        rm = self.together.get(code)
        if not rm:
            return
        rm["members"].pop(cid, None)
        if not rm["members"]:
            self.together.pop(code, None)
            return
        if rm["host_id"] == cid:
            nxt_id, nxt_m = next(iter(rm["members"].items()))
            rm["host_id"] = nxt_id
            rm["host_name"] = nxt_m["name"]
        await self.lt_broadcast(code, {"type": "lt_room", "room": self._lt_snapshot(code)})

    def list_devices(self, uid: int) -> list[dict]:
        if uid <= 0:
            return []
        room = self.rooms.get(uid) or {}
        active_id = self.room_active.get(uid, "")
        out = []
        for cid, info in list(room.items()):
            st = info.get("state") or {}
            out.append({
                "id": cid,
                "name": info.get("name") or "Dispositivo",
                "canPlay": bool(info.get("can_play", True)),
                "isLocal": bool(info.get("is_local", False)),
                "isActive": cid == active_id,
                "paused": bool(st.get("paused", True)),
                "track": st.get("track"),
            })
        return out

    def get_active_state(self, uid: int) -> dict | None:
        if uid <= 0:
            return None
        room = self.rooms.get(uid) or {}
        aid = self.room_active.get(uid)
        if aid and aid in room and room[aid].get("state"):
            return room[aid]["state"]
        for info in room.values():
            if info.get("state"):
                return info["state"]
        return None

    async def send_one(self, ws: WebSocket, payload: dict) -> bool:
        try:
            await ws.send_json(payload)
            return True
        except Exception:
            return False

    async def send_user(self, uid: int, payload: dict, exclude_id: str | None = None):
        if uid <= 0:
            return
        room = self.rooms.get(uid)
        if not room:
            return
        dead = []
        for cid, info in list(room.items()):
            if exclude_id and cid == exclude_id:
                continue
            ok = await self.send_one(info["ws"], payload)
            if not ok:
                dead.append(cid)
        for cid in dead:
            room.pop(cid, None)

    async def broadcast_devices(self, uid: int, exclude_id: str | None = None):
        if uid <= 0:
            return
        await self.send_user(uid, {
            "type": "devices",
            "devices": self.list_devices(uid),
            "activeDeviceId": self.room_active.get(uid) or "",
            "activeState": self.get_active_state(uid),
        }, exclude_id=exclude_id)

_ws_hub = _WsHub()

def _sanitize_ws_state(cid: str, dev_name: str, msg: dict) -> dict:
    raw_t = msg.get("track") if isinstance(msg.get("track"), dict) else None
    track = None
    if raw_t and raw_t.get("videoId"):
        track = {
            "videoId": str(raw_t.get("videoId") or "")[:64],
            "title": str(raw_t.get("title") or "")[:200],
            "artist": str(raw_t.get("artist") or "")[:200],
            "thumbnail": str(raw_t.get("thumbnail") or "")[:500],
            "duration": str(raw_t.get("duration") or "")[:32],
            "local": bool(raw_t.get("local", False)),
        }
    def _num(v, lo, hi, d=0.0):
        try:
            f = float(v)
            return max(lo, min(hi, f)) if f == f else d
        except Exception:
            return d
    return {
        "deviceId": cid,
        "deviceName": dev_name,
        "track": track,
        "paused": bool(msg.get("paused", True)),
        "currentTime": _num(msg.get("currentTime"), 0.0, 86400.0, 0.0),
        "duration": _num(msg.get("duration"), 0.0, 86400.0, 0.0),
        "volume": _num(msg.get("volume"), 0.0, 1.0, 0.8),
        "shuffle": bool(msg.get("shuffle", False)),
        "repeatMode": int(_num(msg.get("repeatMode"), 0, 2, 0)),
        "queueLen": int(_num(msg.get("queueLen"), 0, 5000, 0)),
        "ts": time.time(),
    }

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    global _ws_loop
    ip = _resolve_ws_ip(ws)
    local = _is_local_client(ip)
    if local:
        host_hdr = ws.headers.get("host") or ""
        if not _host_allowed(host_hdr) or not _origin_matches_host(ws.headers.get("origin"), host_hdr):
            await ws.close(code=4403)          # WebSocket cross-site / DNS rebinding contra o "PC Principal"
            return
    if APP_TOKEN:                                   # o /ws também fica atrás do APP_TOKEN (como /api/*)
        tok = (ws.query_params.get("token") or ws.cookies.get("sm_token")
               or (ws.headers.get("authorization") or "").removeprefix("Bearer ")).strip()
        if not _tok_ok(tok):
            await ws.close(code=4401)
            return
    sk_param = ws.query_params.get("sk")
    sk_cookie = ws.cookies.get("sk")
    matched_user, effective_user = await run_in_threadpool(_resolve_guard_user, sk_param, sk_cookie, local)

    if SETTINGS.get("pairing_required") and not local and not matched_user:
        await ws.close(code=4403)
        return

    user = effective_user or {"id": 0, "name": "Convidado", "token": "", "is_admin": 0}
    uid = int(user.get("id") or 0)
    await ws.accept()
    if not _ws_ip_acquire(ip):
        await ws.close(code=4429)                   # IP com conexões demais
        return
    _ws_loop = asyncio.get_running_loop()

    cid = uuid.uuid4().hex[:8]
    default_name = "PC Principal" if local else "Celular / Navegador"
    entry = {
        "id": cid,
        "ws": ws,
        "name": default_name,
        "can_play": True,
        "is_local": local,
        "joined": time.time(),
        "state": None,
    }

    if uid > 0:
        room = _ws_hub.rooms.setdefault(uid, {})
        room[cid] = entry

    await _ws_hub.send_one(ws, {
        "type": "welcome",
        "clientId": cid,
        "userId": uid,
        "userName": str(user.get("name") or "Convidado"),
        "devices": _ws_hub.list_devices(uid) if uid > 0 else [{"id": cid, "name": default_name, "canPlay": True, "isLocal": local, "isActive": False, "paused": True, "track": None}],
        "activeDeviceId": _ws_hub.room_active.get(uid, "") if uid > 0 else "",
        "activeState": _ws_hub.get_active_state(uid) if uid > 0 else None,
    })

    if uid > 0:
        await _ws_hub.broadcast_devices(uid, exclude_id=cid)
        # Envia progresso de jobs em andamento pertencentes a este usuário
        with _pl_jobs_lock:
            active_jobs = [
                _job_snapshot(j) for j in _pl_jobs.values()
                if j.get("user_id") == uid and j.get("status") not in ("concluída", "concluída com erros", "cancelada", "erro")
            ]
        for snap in active_jobs:
            await _ws_hub.send_one(ws, {"type": "job_progress", "job": snap})

    bucket, bucket_ts, bad_joins = _WS_MSG_BURST, time.monotonic(), 0
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > 32768:
                continue
            _now = time.monotonic()
            bucket = min(_WS_MSG_BURST, bucket + (_now - bucket_ts) * _WS_MSG_RATE)
            bucket_ts = _now
            if bucket < 1.0:
                continue                            # acima de 20 msgs/s: descarta
            bucket -= 1.0
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or "")

            if mtype == "ping":
                await _ws_hub.send_one(ws, {"type": "pong"})
                continue

            if mtype == "hello":
                dname = str(msg.get("deviceName") or "").strip()[:48]
                if dname:
                    entry["name"] = dname
                if "canPlay" in msg:
                    entry["can_play"] = bool(msg.get("canPlay"))
                if uid > 0:
                    await _ws_hub.broadcast_devices(uid)
                continue

            if mtype == "lt_create":
                await _ws_hub.lt_leave(cid)
                if len(_ws_hub.together) >= _WS_MAX_ROOMS:
                    await _ws_hub.send_one(ws, {"type": "lt_error", "error": "Muitas salas abertas agora. Tente mais tarde."})
                    continue
                code = secrets.token_hex(4).upper()     # 8 caracteres (4,3 bilhões de combinações)
                _ws_hub.together[code] = {
                    "code": code,
                    "host_id": cid,
                    "host_name": entry["name"],
                    "members": {cid: {"id": cid, "name": entry["name"], "ws": ws}},
                    "state": None,
                }
                _ws_hub.client_room[cid] = code
                await _ws_hub.send_one(ws, {"type": "lt_room", "room": _ws_hub._lt_snapshot(code)})
                continue

            if mtype == "lt_join":
                code = re.sub(r"[^A-Z0-9]", "", str(msg.get("code") or "").upper())[:10]
                rm = _ws_hub.together.get(code)
                if not rm:
                    bad_joins += 1
                    await _ws_hub.send_one(ws, {"type": "lt_error", "error": "Sala não encontrada"})
                    if bad_joins >= _WS_MAX_BAD_JOINS:
                        await ws.close(code=4429)   # tentativa de adivinhar códigos
                        return
                    continue
                await _ws_hub.lt_leave(cid)
                rm["members"][cid] = {"id": cid, "name": entry["name"], "ws": ws}
                _ws_hub.client_room[cid] = code
                snap = _ws_hub._lt_snapshot(code)
                await _ws_hub.send_one(ws, {"type": "lt_room", "room": snap})
                await _ws_hub.lt_broadcast(code, {"type": "lt_room", "room": snap}, exclude_id=cid)
                continue

            if mtype == "lt_leave":
                await _ws_hub.lt_leave(cid)
                await _ws_hub.send_one(ws, {"type": "lt_room", "room": None})
                continue

            if mtype == "lt_sync":
                code = _ws_hub.client_room.get(cid)
                rm = _ws_hub.together.get(code or "")
                if rm and rm.get("host_id") == cid:
                    st = _sanitize_ws_state(cid, entry["name"], msg)
                    rm["state"] = st
                    await _ws_hub.lt_broadcast(code, {"type": "lt_state", "code": code, "state": st}, exclude_id=cid)
                continue

            if mtype == "lt_chat":
                code = _ws_hub.client_room.get(cid)
                txt = str(msg.get("text") or "").strip()[:200]
                if code and txt:
                    await _ws_hub.lt_broadcast(code, {"type": "lt_chat", "fromName": entry["name"], "text": txt, "ts": time.time()})
                continue

            # Visitante anônimo em LAN (uid == 0) não controla dispositivos nem compartilha sala
            if uid <= 0:
                continue

            if mtype == "state":
                prev_st = entry.get("state") or {}
                st = _sanitize_ws_state(cid, entry["name"], msg)
                entry["state"] = st
                if not st["paused"] or not _ws_hub.room_active.get(uid) or _ws_hub.room_active.get(uid) == cid:
                    if st["track"] or not _ws_hub.room_active.get(uid):
                        _ws_hub.room_active[uid] = cid
                await _ws_hub.send_user(uid, {
                    "type": "state",
                    "state": st,
                    "activeDeviceId": _ws_hub.room_active.get(uid) or "",
                }, exclude_id=cid)
                prev_vid = (prev_st.get("track") or {}).get("videoId")
                new_vid = (st.get("track") or {}).get("videoId")
                if prev_vid != new_vid or prev_st.get("paused") != st.get("paused"):
                    await _ws_hub.broadcast_devices(uid)

            elif mtype == "cmd":
                action = str(msg.get("action") or "")
                if action not in _WS_ALLOWED_ACTIONS:
                    continue
                room = _ws_hub.rooms.get(uid) or {}
                target_id = str(msg.get("targetId") or _ws_hub.room_active.get(uid) or "")
                target = room.get(target_id)
                if not target:
                    continue
                await _ws_hub.send_one(target["ws"], {
                    "type": "cmd",
                    "fromId": cid,
                    "fromName": entry["name"],
                    "action": action,
                    "value": msg.get("value"),
                })
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _ws_ip_release(ip)
        await _ws_hub.lt_leave(cid)
        if uid > 0:
            room = _ws_hub.rooms.get(uid)
            if room:
                room.pop(cid, None)
                if _ws_hub.room_active.get(uid) == cid:
                    _ws_hub.room_active.pop(uid, None)
                    for other_id, other_info in room.items():
                        ost = other_info.get("state")
                        if ost and not ost.get("paused"):
                            _ws_hub.room_active[uid] = other_id
                            break
                if not room:
                    _ws_hub.rooms.pop(uid, None)
                    _ws_hub.room_active.pop(uid, None)
                else:
                    await _ws_hub.broadcast_devices(uid)

@app.get("/painel", response_class=HTMLResponse)
def painel(request: Request):
    port = request.url.port or int(os.environ.get("PORT", "8787"))
    on = bool(SETTINGS.get("pairing_required"))
    cf_on = _cf_is_active()
    ips = _candidate_ips_cached()
    primary_ip = ips[0] if ips else "127.0.0.1"
    with db() as con:
        users = [dict(r) for r in con.execute(
            "SELECT id, name, token, created_at, last_seen, is_admin FROM users ORDER BY is_admin DESC, id ASC"
        ).fetchall()]
    return HTMLResponse(render_painel_html(
        users=users,
        port=port,
        primary_ip=primary_ip,
        pairing_on=on,
        cf_on=cf_on,
        cf_url=_CF_TUNNEL_URL,
        cf_status=_CF_TUNNEL_STATUS,
        painel_css=_PAINEL_CSS,
    ))

def _check_csrf(request: Request):
    sec_site = request.headers.get("sec-fetch-site")
    if sec_site in ("cross-site",):
        raise HTTPException(403, "Acesso cross-site negado")
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    host = request.headers.get("host") or ""
    if origin:
        parsed = urllib.parse.urlparse(origin)
        if not parsed.netloc or parsed.netloc != host:
            raise HTTPException(403, "Origem inválida")
    elif referer:
        parsed = urllib.parse.urlparse(referer)
        if not parsed.netloc or parsed.netloc != host:
            raise HTTPException(403, "Referer inválido")

@app.post("/painel/toggle")
def painel_toggle(request: Request):
    _check_csrf(request)
    SETTINGS["pairing_required"] = not bool(SETTINGS.get("pairing_required"))
    _save_settings()
    return {"pairing_required": SETTINGS["pairing_required"]}

@app.post("/painel/rekey")
def painel_rekey(request: Request):
    _check_csrf(request)
    new_key = secrets.token_urlsafe(12)
    SETTINGS["pair_key"] = new_key
    _save_settings()
    with db() as con:
        con.execute("UPDATE users SET token=? WHERE id=1", (new_key,))
    return {"pair_key": new_key}

@app.post("/painel/users")
async def painel_create_user(request: Request):
    _check_csrf(request)
    form = await request.form()
    name = str(form.get("name") or "").strip()[:40]
    if not name:
        raise HTTPException(400, "O nome do usuário não pode ser vazio")
    tok = secrets.token_urlsafe(12)
    with db() as con:
        con.execute("INSERT INTO users (name, token, is_admin) VALUES (?, ?, 0)", (name, tok))
    return RedirectResponse("/painel", status_code=303)

@app.post("/painel/users/{uid}/rekey")
def painel_rekey_user(uid: int, request: Request):
    _check_csrf(request)
    new_tok = secrets.token_urlsafe(12)
    with db() as con:
        con.execute("UPDATE users SET token=? WHERE id=?", (new_tok, uid))
        if uid == 1:
            SETTINGS["pair_key"] = new_tok
            _save_settings()
    return RedirectResponse("/painel", status_code=303)

@app.post("/painel/users/{uid}/delete")
def painel_delete_user(uid: int, request: Request):
    _check_csrf(request)
    if uid == 1:
        raise HTTPException(400, "Não é permitido excluir o usuário principal/admin")
    with db() as con:
        con.execute("DELETE FROM favorites WHERE user_id=?", (uid,))
        con.execute("DELETE FROM history WHERE user_id=?", (uid,))
        con.execute("DELETE FROM next_map WHERE user_id=?", (uid,))
        con.execute("DELETE FROM stations WHERE user_id=?", (uid,))
        con.execute("DELETE FROM podcast_subs WHERE user_id=?", (uid,))
        con.execute("DELETE FROM podcast_progress WHERE user_id=?", (uid,))
        con.execute("DELETE FROM live_radio_favs WHERE user_id=?", (uid,))
        con.execute("DELETE FROM playlist_items WHERE playlist_id IN (SELECT id FROM local_playlists WHERE user_id=?)", (uid,))
        con.execute("DELETE FROM local_playlists WHERE user_id=?", (uid,))
        con.execute("DELETE FROM users WHERE id=?", (uid,))
    return RedirectResponse("/painel", status_code=303)

@app.post("/painel/tunnel/toggle")
def painel_tunnel_toggle(request: Request):
    _check_csrf(request)
    cf_on = _cf_is_active()
    if cf_on:
        _stop_cloudflared_tunnel()
        SETTINGS["cloudflare_tunnel"] = False
    else:
        port = request.url.port or int(os.environ.get("PORT", "8787"))
        _start_cloudflared_tunnel(port)
        SETTINGS["cloudflare_tunnel"] = True
    _save_settings()
    return {"ok": True, "active": not cf_on, "status": _CF_TUNNEL_STATUS}

@app.get("/api/tunnel/status")
def tunnel_status(request: Request):
    _require_admin(request)
    cf_on = _cf_is_active()
    url = _CF_TUNNEL_URL
    pair_url = f"{url}/?sk={_pair_key()}" if url else None
    return {"status": _CF_TUNNEL_STATUS, "active": cf_on, "url": url, "pair_url": pair_url}

# ---------- Banco ----------
@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA synchronous=NORMAL")   # é por conexão: sem isto só a do init_db usava NORMAL (as demais, FULL)
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def init_db():
    with db() as con:
        try:
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA synchronous=NORMAL;")
        except Exception:
            pass
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            last_seen TEXT,
            is_admin INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS favorites (user_id INTEGER NOT NULL DEFAULT 1, video_id TEXT NOT NULL, title TEXT, artist TEXT, thumbnail TEXT, added_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (user_id, video_id));
        CREATE TABLE IF NOT EXISTS history (user_id INTEGER NOT NULL DEFAULT 1, video_id TEXT NOT NULL, title TEXT, artist TEXT, thumbnail TEXT, played_at TEXT DEFAULT CURRENT_TIMESTAMP, play_count INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, video_id));
        CREATE TABLE IF NOT EXISTS local_playlists (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL DEFAULT 1, name TEXT NOT NULL, UNIQUE(user_id, name));
        CREATE TABLE IF NOT EXISTS playlist_items (playlist_id INTEGER, video_id TEXT, title TEXT, artist TEXT, thumbnail TEXT, position INTEGER, PRIMARY KEY (playlist_id, video_id));
        CREATE TABLE IF NOT EXISTS stations (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL DEFAULT 1, name TEXT, seed_id TEXT, seed_title TEXT, seed_artist TEXT, seed_thumb TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS plays (video_id TEXT PRIMARY KEY, n INTEGER DEFAULT 0, last_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS next_map (
            user_id INTEGER NOT NULL DEFAULT 1,
            prev_id TEXT NOT NULL,
            next_id TEXT NOT NULL,
            title TEXT,
            artist TEXT,
            thumbnail TEXT,
            n INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, prev_id, next_id)
        );
        CREATE TABLE IF NOT EXISTS uploads (
            id TEXT PRIMARY KEY, file TEXT UNIQUE, title TEXT, artist TEXT,
            album TEXT, dur REAL, art TEXT, added TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS cache_entries (
            video_id TEXT PRIMARY KEY,
            content_type TEXT DEFAULT 'audio/mp4',
            size INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL DEFAULT 0,
            at REAL NOT NULL DEFAULT 0,
            title TEXT DEFAULT '',
            artist TEXT DEFAULT '',
            client TEXT DEFAULT ''
        );
        """)
        # Garante usuário 1 (Principal / Admin)
        u1 = con.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        if not u1:
            tok = ""
            try:
                sf = DATA / "settings.json"
                if sf.exists():
                    tok = json.loads(sf.read_text(encoding="utf-8")).get("pair_key") or ""
            except Exception:
                pass
            if not tok:
                tok = secrets.token_urlsafe(9)
            con.execute("INSERT INTO users (id, name, token, is_admin) VALUES (1, 'Principal (Admin)', ?, 1)",
                        (tok,))

        # Migração suave de bases antigas para multi-usuário
        fav_cols = [r[1] for r in con.execute("PRAGMA table_info(favorites)").fetchall()]
        if "user_id" not in fav_cols:
            con.execute("""CREATE TABLE IF NOT EXISTS favorites_v2 (
                user_id INTEGER NOT NULL DEFAULT 1,
                video_id TEXT NOT NULL,
                title TEXT, artist TEXT, thumbnail TEXT,
                added_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, video_id)
            )""")
            con.execute("""INSERT OR IGNORE INTO favorites_v2 (user_id, video_id, title, artist, thumbnail, added_at)
                           SELECT 1, video_id, title, artist, thumbnail, added_at FROM favorites""")
            con.execute("DROP TABLE favorites")
            con.execute("ALTER TABLE favorites_v2 RENAME TO favorites")

        hist_cols = [r[1] for r in con.execute("PRAGMA table_info(history)").fetchall()]
        if "user_id" not in hist_cols:
            con.execute("""CREATE TABLE IF NOT EXISTS history_v2 (
                user_id INTEGER NOT NULL DEFAULT 1,
                video_id TEXT NOT NULL,
                title TEXT, artist TEXT, thumbnail TEXT,
                played_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, video_id)
            )""")
            con.execute("""INSERT OR IGNORE INTO history_v2 (user_id, video_id, title, artist, thumbnail, played_at)
                           SELECT 1, video_id, title, artist, thumbnail, played_at FROM history""")
            con.execute("DROP TABLE history")
            con.execute("ALTER TABLE history_v2 RENAME TO history")

        hist_cols = [r[1] for r in con.execute("PRAGMA table_info(history)").fetchall()]
        if "play_count" not in hist_cols:
            con.execute("ALTER TABLE history ADD COLUMN play_count INTEGER NOT NULL DEFAULT 1")
            con.execute("""UPDATE history SET play_count = COALESCE(
                (SELECT CASE WHEN n > 1 THEN n ELSE 1 END FROM plays WHERE plays.video_id = history.video_id), 1
            ) WHERE user_id = 1""")

        pl_cols = [r[1] for r in con.execute("PRAGMA table_info(local_playlists)").fetchall()]
        if "user_id" not in pl_cols:
            con.execute("""CREATE TABLE IF NOT EXISTS local_playlists_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                UNIQUE (user_id, name)
            )""")
            con.execute("""INSERT OR IGNORE INTO local_playlists_v2 (id, user_id, name)
                           SELECT id, 1, name FROM local_playlists""")
            con.execute("DROP TABLE local_playlists")
            con.execute("ALTER TABLE local_playlists_v2 RENAME TO local_playlists")

        nm_cols = [r[1] for r in con.execute("PRAGMA table_info(next_map)").fetchall()]
        if "user_id" not in nm_cols:
            con.execute("""CREATE TABLE IF NOT EXISTS next_map_v2 (
                user_id INTEGER NOT NULL DEFAULT 1,
                prev_id TEXT NOT NULL,
                next_id TEXT NOT NULL,
                title TEXT,
                artist TEXT,
                thumbnail TEXT,
                n INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, prev_id, next_id)
            )""")
            con.execute("""INSERT OR IGNORE INTO next_map_v2 (user_id, prev_id, next_id, n)
                           SELECT 1, prev_id, next_id, n FROM next_map""")
            con.execute("DROP TABLE next_map")
            con.execute("ALTER TABLE next_map_v2 RENAME TO next_map")
        # Migração suave de estações para multi-usuário
        st_cols = [r[1] for r in con.execute("PRAGMA table_info(stations)").fetchall()]
        if "user_id" not in st_cols:
            con.execute("ALTER TABLE stations ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        # migração suave: ano e gênero das faixas importadas (colunas novas)
        for col, typ in (("year", "INTEGER DEFAULT 0"), ("genre", "TEXT DEFAULT ''")):
            try:
                con.execute(f"ALTER TABLE uploads ADD COLUMN {col} {typ}")
            except Exception:
                pass   # coluna já existe
        con.executescript("""
        CREATE INDEX IF NOT EXISTS idx_cache_entries_at ON cache_entries(at DESC);
        CREATE INDEX IF NOT EXISTS idx_favorites_user_added ON favorites(user_id, added_at DESC);
        CREATE INDEX IF NOT EXISTS idx_history_user_played ON history(user_id, played_at DESC);
        CREATE INDEX IF NOT EXISTS idx_local_playlists_user ON local_playlists(user_id);
        CREATE INDEX IF NOT EXISTS idx_playlist_items_pl_pos ON playlist_items(playlist_id, position);
        CREATE INDEX IF NOT EXISTS idx_stations_user ON stations(user_id);
        CREATE INDEX IF NOT EXISTS idx_next_map_user_prev_n ON next_map(user_id, prev_id, n DESC);
        CREATE INDEX IF NOT EXISTS idx_plays_n_last ON plays(n DESC, last_at DESC);
        CREATE TABLE IF NOT EXISTS podcast_subs (
            user_id INTEGER NOT NULL DEFAULT 1,
            browse_id TEXT NOT NULL,
            title TEXT,
            author TEXT,
            thumbnail TEXT,
            added_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, browse_id)
        );
        CREATE TABLE IF NOT EXISTS podcast_progress (
            user_id INTEGER NOT NULL DEFAULT 1,
            video_id TEXT NOT NULL,
            title TEXT,
            artist TEXT,
            thumbnail TEXT,
            position REAL NOT NULL DEFAULT 0,
            duration REAL NOT NULL DEFAULT 0,
            completed INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, video_id)
        );
        CREATE TABLE IF NOT EXISTS live_radio_favs (
            user_id INTEGER NOT NULL DEFAULT 1,
            stationuuid TEXT NOT NULL,
            name TEXT,
            country TEXT,
            tags TEXT,
            favicon TEXT,
            stream_url TEXT NOT NULL,
            bitrate INTEGER DEFAULT 0,
            added_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, stationuuid)
        );
        """)
init_db()

# ---------- YouTube Music (API pública anônima: busca e letras não precisam de login) ----------
def _new_yt() -> YTMusic:
    """YTMusic com a sessão interna sob nosso controle: IPv4 forçado (anti-stall
    de IPv6 quebrado) e timeout em TODAS as chamadas (a lib não põe nenhum)."""
    inst = YTMusic()
    try:
        inst._session = _mount_ipv4(_TimeoutSession())
    except Exception:
        pass
    return inst

yt = _new_yt()

# ---------- Extração de URL de áudio ----------
class _QuietLogger:
    """Silencia o stdout/stderr do yt-dlp (os 'ERROR: [youtube] ...' que poluíam o console
    vinham dos clients perdedores da disputa paralela; os erros reais chegam via exceção)."""
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass

URL_TTL = 4 * 3600
# Ordem de tentativa, em ondas de RACE_WAVE clients em paralelo (guia de PO Token do yt-dlp, out/2026):
#   android_vr  → NÃO exige PO Token; quando está de pé vence em 1–3s — porém não
#                 serve vídeos "Made for kids" e o YouTube vem restringindo
#   mweb        → funciona bem COM o provedor de PO Token (bgutil :4416) — foi o
#                 vencedor mais consistente nos logs reais (7–13s; mais lento, porém
#                 quase nunca morre — cobre o android_vr quando ele tomba)
#   None        → padrão do yt-dlp instalado (muda conforme a versão)
#   web_safari  → formatos HLS; SEM PO Token válido devolve só DRM
#                 ("Requested format is not available")
#   tv          → sem cookies falha sempre ("The page needs to be reloaded"); só
#                 fica de pé com cookies.txt (USE_COOKIES=1 / switch no painel)
# (o client "ios" foi testado e removido: falhou sempre com "Requested format is not available")
PLAYER_CLIENTS = [None, ["mweb"], ["android_vr"]]
# android_vr em 1º, mweb em 2º (2ª análise independente — mistral/out-2026 — bateu
# com a nossa): com o race_wave padrão (2) os dois CAEM NA MESMA 1ª ONDA e correm
# em paralelo — android_vr de pé ganha em 1–3s (sem PO Token); vídeo "Made for
# kids" derruba SÓ ele e o mweb cobre na mesma onda; android_vr morto sai de
# circulação pela saúde de clients (_client_health) e a sondagem periódica o
# reavalia sem custo de parede. Com race_wave=1 a ordem estática importa:
# android_vr primeiro = partida rápida, e o _prefer_last_ok aprende o vencedor
# real depois do 1º sucesso de qualquer jeito.
# web_safari/tv saíram da lista FIXA e viraram CONDICIONAIS a cookies
# (_clients_full abaixo — apontamento do gemini 3.8 com o SEU log real, out/2026):
# sem cookies os dois têm win-rate ~0 — web_safari "Requested format is not
# available" (DRM sem PO Token, 7 falhas seguidas) e tv "The page needs to be
# reloaded" (4 seguidas) — e cada tentativa doente custava 5–12s nas correntes
# onde eram tentados: URLs de 17–23s vs 7–9s quando a onda acerta direto.
# Com cookies.txt ativo eles VOLTAM (o resgate clássico da 2026-10-24.2 fica
# de pé; a saúde de clients continua valendo pra todo mundo).
_COOKIE_CLIENTS = [["web_safari"], ["tv"]]
if os.environ.get("YT_CLIENTS"):
    PLAYER_CLIENTS = [[c.strip() for c in os.environ["YT_CLIENTS"].split(",") if c.strip()]]

def _clients_full():
    """Lista EFETIVA de clients desta rodada. Base = PLAYER_CLIENTS; web_safari/tv
    só entram com cookies de verdade (switch do painel + cookies.txt na pasta).
    Recalculado a cada extração: ligar/desligar cookies no painel muda a disputa
    NA HORA, sem reiniciar o servidor. YT_CLIENTS explícito manda mais que tudo
    (re-lido a cada chamada — exportou outro valor, a próxima faixa já obedece)."""
    if os.environ.get("YT_CLIENTS"):
        return [[c.strip() for c in os.environ["YT_CLIENTS"].split(",") if c.strip()]]
    if SETTINGS.get("use_cookies") and COOKIES_FILE.exists():
        return list(PLAYER_CLIENTS) + [list(c) for c in _COOKIE_CLIENTS]
    return list(PLAYER_CLIENTS)
RACE_WAVE = 2            # era 4 em paralelo → 4x mais requisições = rate limit do YouTube
EXTRACT_TIMEOUT = 25     # era 15: com só o mweb de pé (out/2026), os sucessos reais no
                         # PC do usuário chegam a 8–13s (PO Token + SigSolve) — teto de
                         # 15s cortava o mweb no meio e derrubava a onda INTEIRA junto
                         # (a causa dos timeouts em cascata). 25s dá folga sem estourar
                         # o teto total; clients mortos já não participam (saúde).
TOTAL_EXTRACT_TIMEOUT = 48  # teto da soma das ondas (com panes, mweb ainda alcança)
FAIL_COOLDOWN = 12.0     # evita martelar o YouTube quando ele acabou de bloquear
MAX_CACHE = 400

_stream_cache: dict[str, tuple[float, dict]] = {}
_fail_cache: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()
# Dois pools separados de propósito:
#   _extract_pool → só _extract_one, que nunca espera outra tarefa (sempre progride)
#   _orch_pool    → _extract, que espera as ondas. Se ficassem no mesmo pool, os
#                   "gerentes" ocupariam todos os workers e travariam esperando
#                   workers que nunca ficariam livres (deadlock até o timeout).
_extract_pool = cf.ThreadPoolExecutor(max_workers=12)
_orch_pool = cf.ThreadPoolExecutor(max_workers=8)
# Clients cuja URL já devolveu 403 no stream (por vídeo): a renovação passa a
# EVITAR esses clients em vez de repetir o mesmo e esbarrar no mesmo 403.
_bad_clients: dict[str, tuple[float, set]] = {}
BAD_CLIENT_TTL = 300.0                    # 5 min de "memória" por vídeo (o 403 do googlevideo costuma ser transitório)
_inflight: dict[tuple, cf.Future] = {}    # extrações em andamento (single-flight)
_inflight_lock = threading.Lock()

# ---------- Saúde dos clients (memória global de quem está doente) ----------
# O YouTube (out/2026) deixou android_vr/web_safari/tv intermitentes: tentar
# client morto custa de 1 a 8s por vídeo (e cheira a erro no log). Depois de
# CLIENT_FAIL_STREAK falhas seguidas o client tira folga de CLIENT_SKIP_TTL;
# mesmo de folga, é sondado 1x a cada CLIENT_PROBE_EVERY pra reavaliar — o
# YouTube melhora/piora sem avisar, então ninguém é banido pra sempre.
_client_health: dict[str, dict] = {}   # label → {"fails": int, "until": float, "last_try": float}
_health_lock = threading.Lock()
CLIENT_FAIL_STREAK = 2
CLIENT_SKIP_TTL = 600.0      # 10 min de folga
CLIENT_PROBE_EVERY = 90.0    # sondagem periódica mesmo de folga

def _client_healthy(clients_list) -> tuple[list, list]:
    """Separa (aptos, de folga). Client de folga ainda é liberado 1x a cada
    CLIENT_PROBE_EVERY s — a sondagem reavalia sem nunca banir pra sempre."""
    now = time.time()
    ok, skipped = [], []
    with _health_lock:
        for c in clients_list:
            lbl = _label(c)
            h = _client_health.get(lbl)
            if h and h["fails"] >= CLIENT_FAIL_STREAK and now < h["until"]:
                if now - h.get("last_try", 0.0) >= CLIENT_PROBE_EVERY:
                    h["last_try"] = now      # libera esta rodada como sondagem
                    ok.append(c)
                else:
                    skipped.append(lbl)
            else:
                ok.append(c)
    return ok, skipped

def _client_mark_fail(lbl: str):
    if not lbl:
        return
    with _health_lock:
        h = _client_health.setdefault(lbl, {"fails": 0, "until": 0.0, "last_try": 0.0})
        h["fails"] += 1
        h["last_try"] = time.time()
        if h["fails"] >= CLIENT_FAIL_STREAK:
            h["until"] = time.time() + CLIENT_SKIP_TTL
            print(f"🩶 client {lbl} tira folga de {CLIENT_SKIP_TTL/60:.0f} min "
                  f"({h['fails']} falhas seguidas) — volta a ser sondado a cada {CLIENT_PROBE_EVERY:.0f}s")

def _client_mark_ok(lbl: str):
    if not lbl:
        return
    with _health_lock:
        _client_health[lbl] = {"fails": 0, "until": 0.0, "last_try": time.time()}

# ---------- "Pre-tests": medir os clients ANTES de o usuário clicar ----------
# Medição real (out/2026, esta máquina, mesmo vídeo, 2 rodadas cada):
#   enxuto (sem EJS) .................. 4,07s
#   + remote_components= ejs:github .... 7,07s   ← ~3s por faixa, e só rende
#                                                  1 formato a mais
# ou seja: o solucionador JS remoto é caro e quase sempre desnecessário. Aqui
# ele vira PLANO B (degral na falha), não pedágio em toda extração. As medições
# abaixo decidem a ordem dos clients e se o EJS é mesmo preciso — guardadas em
# settings.json entre execuções.
_CLIENT_MS: dict[str, int] = {}      # label → latência medida (ms) do caminho enxuto
_EJS: dict = {"needed": None,       # None = não medido · True = obrigatório · False = dispensável
              "at": 0.0,             # quando foi medido
              "probe_video": "dQw4w9WgXcQ",
              "last_ms": None,
              "streak_fail": 0,     # falhas seguidas no caminho enxuto
              "streak_ok": 0}       # sucessos seguidos no caminho enxuto
_probe_lock = threading.Lock()
# Um vídeo problemático NÃO pode congelar o app no caminho lento: só liga o EJS
# depois de EJS_FALHAS falhas seguidas, e volta a tentar o enxuto após EJS_TTL
# (o YouTube muda de comportamento sem avisar).
EJS_FALHAS_PARA_LIGAR = 2
EJS_ACERTOS_PARA_DESLIGAR = 3
EJS_TTL = 6 * 3600


def _mark_client_ms(lbl: str, seconds: float):
    """Média móvel (2/3 do histórico + 1/3 da medição nova) — suaviza o ruído
    de rede sem esconder uma piora de verdade."""
    if not lbl or seconds <= 0:
        return
    ms = int(seconds * 1000)
    with _health_lock:
        old = _CLIENT_MS.get(lbl)
        _CLIENT_MS[lbl] = ms if old is None else int(old * 0.66 + ms * 0.34)


def _set_ejs(needed: bool, motivo: str = ""):
    with _health_lock:
        prev = _EJS.get("needed")
        _EJS["needed"] = bool(needed)
        _EJS["at"] = time.time()
        _EJS["streak_fail"] = 0
        _EJS["streak_ok"] = 0
    if prev != needed:
        print(f"🧪 solucionador JS (EJS): {'LIGADO — ' + motivo if needed else 'dispensado — extração enxuta resolveu'}")
        try:
            SETTINGS["ejs_needed"] = bool(needed)
            _save_settings()
        except Exception:
            pass


def _ordered_clients(clients_list: list) -> list:
    """Ordem por latência MEDIDA (quem não foi medido vai depois, na ordem
    original). Com race_wave=1 isso é a diferença entre 4s e 9s na 1ª faixa."""
    with _health_lock:
        if not _CLIENT_MS:
            return clients_list
        ms_snap = dict(_CLIENT_MS)
    def chave(item):
        i, c = item
        ms = ms_snap.get(_label(c))
        return (0 if ms is not None else 1, ms or 10 ** 9, i)
    return [c for _, c in sorted(enumerate(clients_list), key=chave)]


def _extract_one_adaptive(video_id: str, clients) -> dict:
    """Caminho enxuto primeiro (~4s mais rápido nas medições); o solucionador JS
    remoto só entra se ele falhar — e só fica ligado depois de falhar seguido."""
    with _health_lock:
        need = _EJS.get("needed")
        ejs_at = float(_EJS.get("at") or 0)
    if need and (time.time() - ejs_at < EJS_TTL):
        return _extract_one(video_id, clients, ejs=True)
    t0 = time.time()
    try:
        data = _extract_one(video_id, clients, ejs=False)
        _mark_client_ms(data.get("client"), time.time() - t0)
        with _health_lock:
            _EJS["streak_ok"] = int(_EJS.get("streak_ok") or 0) + 1
            _EJS["streak_fail"] = 0
            turn_off = bool(need and _EJS["streak_ok"] >= EJS_ACERTOS_PARA_DESLIGAR)
        if turn_off:
            _set_ejs(False, "")
        return data
    except Exception as first:
        msg_low = str(first).lower()
        if any(tok in msg_low for tok in ("requested format is not available", "sign in", "unavailable", "private video", "cancelado")):
            raise first
        with _health_lock:
            _EJS["streak_fail"] = int(_EJS.get("streak_fail") or 0) + 1
            _EJS["streak_ok"] = 0
            turn_on_count = _EJS["streak_fail"]
        try:
            data = _extract_one(video_id, clients, ejs=True)
            if turn_on_count >= EJS_FALHAS_PARA_LIGAR:
                _set_ejs(True, f"{_label(clients)} só entregou a URL com o EJS")
            return data
        except Exception:
            raise first

def _probe_url_ok(data: dict) -> tuple[bool, int | None]:
    """Confirma que o CDN (googlevideo) aceita a URL extraída (sem 403/410)."""
    url = (data or {}).get("url") or ""
    if not url:
        return False, None
    hdrs = {"User-Agent": UA, **(data.get("headers") or {})}
    proxies = {"https": YT_PROXY} if YT_PROXY else None
    for rh in ({"Range": "bytes=0-1023"}, {}):
        try:
            r = session.get(url, headers={**hdrs, **rh}, stream=True, timeout=(3, 5), proxies=proxies)
            st = r.status_code
            r.close()
            if st < 400:
                return True, st
            if st != 403:
                return False, st
        except Exception:
            return False, None
    return False, 403


def _probe_engine(full: bool = True) -> dict:
    """Sondagem: mede os clients de verdade (vídeo-canário) e calibra o motor.
    Roda em segundo plano e PARA se alguém começar a tocar — sondagem nunca
    disputa banda com o play do usuário."""
    if not _probe_lock.acquire(blocking=False):
        return {"ok": False, "motivo": "sondagem já em andamento"}
    try:
        with _health_lock:
            canario = _EJS["probe_video"]
        resultado = {}
        try:
            if not full:
                alvos = [PLAYER_CLIENTS[0]]
            else:
                alvos = _ordered_clients([c for c in _clients_full()])[:4]
            for clients in alvos:
                if _wanted:                     # usuário tocando: sai de cena
                    print("🧪 sondagem pausada: já tem faixa tocando")
                    break
                lbl = _label(clients)
                t0 = time.time()
                try:
                    d = _extract_one(canario, clients, ejs=False)
                    dt = time.time() - t0
                    ok_cdn, st_cdn = _probe_url_ok(d)
                    if ok_cdn:
                        _mark_client_ms(lbl, dt)
                        resultado[lbl] = {"ms": int(dt * 1000), "ok": True}
                    else:
                        with _health_lock:
                            _CLIENT_MS.pop(lbl, None)
                        resultado[lbl] = {"ms": None, "ok": False, "erro": f"CDN HTTP {st_cdn}"}
                        print(f"🧪 {lbl}: extraiu URL mas CDN devolveu HTTP {st_cdn}")
                except Exception as e:
                    with _health_lock:
                        _CLIENT_MS.pop(lbl, None)
                    resultado[lbl] = {"ms": None, "ok": False, "erro": str(e)[:90]}
                    print(f"🧪 {lbl}: enxuto falhou na sondagem ({str(e)[:70]})")
                time.sleep(0.8)                  # não vira rajada no YouTube
        finally:
            with _health_lock:
                _EJS["last_ms"] = {k: v.get("ms") for k, v in resultado.items()}
                _EJS["at"] = time.time()
                ms_snap = dict(_CLIENT_MS)
                ejs_val = _EJS.get("needed")
            if resultado and not any(v["ok"] for v in resultado.values()):
                _set_ejs(True, "nenhum client entregou URL no caminho enxuto")
            elif any(v["ok"] for v in resultado.values()):
                _set_ejs(False, "")
            try:
                SETTINGS["client_ms"] = ms_snap
                _save_settings()
            except Exception:
                pass
            with _health_lock:
                ejs_val = _EJS.get("needed")
        print(f"🧪 sondagem concluída: {resultado}")
        return {"ok": True, "resultado": resultado, "ejs": ejs_val}
    finally:
        _probe_lock.release()


def _probe_boot():
    """Chamada no arranque: espera o servidor respirar e mede sem pressa."""
    time.sleep(6)
    try:
        _probe_engine(full=True)
    except Exception as e:
        print(f"🧪 sondagem de arranque falhou: {str(e)[:120]}")


def _warm_ttfb(data: dict):
    """Aquece DNS+TCP+TLS do host do googlevideo com um Range de 1 KB. O <audio>
    paga ~1,4s no 1º byte; parte disso é handshake que dá para adiantar aqui."""
    url = (data or {}).get("url")
    if not url:
        return
    def run():
        try:
            headers = {"User-Agent": UA, "Range": "bytes=0-1023", **(data.get("headers") or {})}
            r = session.get(url, headers=headers, stream=True, timeout=(4, 8),
                            proxies={"https": YT_PROXY} if YT_PROXY else None)
            r.close()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()

# ---------- Configurações em tempo de execução (settings.json) ----------
SETTINGS_FILE = DATA / "settings.json"
SETTINGS: dict = {}

def _load_settings():
    d = {
        "cache_enabled": True,                 # cache de áudio em disco (pasta cache/)
        "cache_limit_mb": 512,                 # limite do cache (50–10240)
        "prefetch_next": True,                 # pré-baixa a próxima faixa da fila para o cache
        "race_wave": RACE_WAVE,                # clients em paralelo por onda (1–4)
        "extract_timeout": EXTRACT_TIMEOUT,    # timeout por onda (10–60s)
        "mp3_quality": "192",                  # bitrate dos downloads (128/192/320)
        "force_ipv4": FORCE_IPV4,              # era variável de ambiente; agora dá pra ligar no painel
        "use_cookies": USE_COOKIES,            # idem (precisa do cookies.txt na pasta)
        "smart_cache": True,                   # cache inteligente: repetidas/favoritas sobrevivem mais
        "learn_next": True,                    # aprende o que você ouve em seguida e pré-guarda
        "pairing_required": False,             # fechadura: só entra quem pareou pelo QR
        "pair_key": "",                        # chave do pareamento; vazia = gera na 1ª necessidade
        "cloudflare_tunnel": False,            # túnel Cloudflare Quick Tunnel (acesso na rua sem abrir portas)
        "hifi_enabled": False,                 # modo Hi-Fi opcional (Tidal FLAC via API hifi-restapi)
        "hifi_api_url": "",                    # URL base da API compatível com hifi-restapi
        "hifi_quality": "LOSSLESS",            # LOSSLESS (16-bit) ou HI_RES_LOSSLESS (24-bit)
        "ejs_needed": None,                    # None = sondagem ainda não decidiu
        "client_ms": {},                       # latência medida por client (ms)
    }
    if SETTINGS_FILE.exists():
        try:
            d.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"⚠️ settings.json inválido ({e}); usando padrões.")
    # migração: teto por onda abaixo de 15s zerava ondas inteiras (sucessos reais
    # em 7.8–8.8s e o stall de IPv6 já resolvido — valores velhos do painel, 10/12s,
    # eram calibração de outra era). Sobe para o novo padrão.
    if int(d.get("extract_timeout") or 0) < EXTRACT_TIMEOUT:
        d["extract_timeout"] = EXTRACT_TIMEOUT
    SETTINGS.clear()
    SETTINGS.update(d)
    # calibração medida em execuções anteriores (economiza a 1ª extração lenta)
    try:
        if d.get("ejs_needed") is not None:
            _EJS["needed"] = bool(d["ejs_needed"])
        for k, v in (d.get("client_ms") or {}).items():
            if isinstance(v, (int, float)) and v > 0:
                _CLIENT_MS[str(k)] = int(v)
    except Exception:
        pass

_settings_lock = threading.Lock()

def _save_settings():
    with _settings_lock:
        try:
            payload = json.dumps(dict(SETTINGS), indent=2, ensure_ascii=False)
            tmp = SETTINGS_FILE.with_name(f"settings.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, SETTINGS_FILE)
        except Exception as e:
            print(f"⚠️ não consegui salvar settings.json: {e}")

_load_settings()

# Vídeos com pedido de stream ATIVO. Suporta vários aparelhos na rede ao mesmo
# tempo: a troca de música num aparelho NÃO cancela a extração do outro — uma
# extração "urgent" só é cancelada quando NINGUÉM está mais pedindo aquele vídeo.
_wanted: dict[str, int] = {}
_wanted_lock = threading.Lock()

def _want(video_id: str):
    with _wanted_lock:
        _wanted[video_id] = _wanted.get(video_id, 0) + 1

def _unwant(video_id: str):
    with _wanted_lock:
        n = _wanted.get(video_id, 0) - 1
        if n <= 0:
            _wanted.pop(video_id, None)
        else:
            _wanted[video_id] = n

def _wait_if_user_busy(max_wait: float = 15.0):
    """Pausa extrações de fundo (pré-cache/busca) enquanto há play ativo."""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        with _wanted_lock:
            busy = bool(_wanted)
        if not busy:
            return
        time.sleep(0.35)

_last_ok = {"label": None}    # último client que entregou áudio SEM 403 → tenta primeiro na próxima

def _record_cdn_ok(lbl: str):
    if not lbl:
        return
    with _health_lock:
        _last_ok["label"] = lbl
    _client_mark_ok(lbl)

def _prefer_last_ok(clients):
    with _health_lock:
        last = _last_ok["label"]
    if not last:
        return clients
    first = [c for c in clients if _label(c) == last]
    return first + [c for c in clients if _label(c) != last]

def _label(clients):
    return ",".join(clients) if clients else "padrão"

def _mark_bad_client(video_id: str, client: str):
    if not client:
        return
    with _cache_lock:
        ts, s = _bad_clients.get(video_id, (0.0, set()))
        if time.time() - ts > BAD_CLIENT_TTL:
            s = set()
        s.add(client)
        _bad_clients[video_id] = (time.time(), s)

def _bad_clients_for(video_id: str) -> set:
    with _cache_lock:
        ts, s = _bad_clients.get(video_id, (0.0, set()))
        return set(s) if s and time.time() - ts <= BAD_CLIENT_TTL else set()

def _base_ydl_opts(ejs: bool | None = None) -> dict:
    """ejs: força (True) ou dispensa (False) o solucionador JS remoto. None =
    decide pelo que a sondagem mediu (_EJS). Medido nesta máquina: o EJS custa
    ~3s POR EXTRAÇÃO (4,07s → 7,07s) e só acrescenta 1 formato de áudio."""
    if ejs is None:
        ejs = bool(_EJS.get("needed"))
    opts = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "logger": _QuietLogger(),
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "retries": 3,
        "extractor_retries": 3,      # "The page needs to be reloaded" é intermitente: retry resolve
        "file_access_retries": 3,
        "geo_bypass": True,
        # PO Token automático via plugin bgutil (o equivalente do zemer-cipher que
        # o Metrolist usa): sem ele, os formatos https do mweb/web vêm SEM token e
        # "may yield HTTP Error 403" — exatamente os 403 do stream que víamos.
        # O Deno resolve sozinho (script mode, já instalado); token fica em cache.
        "extractor_args": {"youtube": {"fetch_pot": ["auto"]}},
    }
    if ejs:
        # Plano B, não pedágio: só entra quando o caminho enxuto falha (ou quando
        # a sondagem provou que o player atual exige). Era o maior custo oculto
        # da extração — ~3s por faixa.
        opts["remote_components"] = ["ejs:github"]
    if YT_PROXY:
        opts["proxy"] = YT_PROXY
    if SETTINGS.get("force_ipv4"):
        opts["source_address"] = "0.0.0.0"
    if SETTINGS.get("use_cookies") and COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts

def _is_direct_media(url: str, proto: str) -> bool:
    """True para links de mídia direta (googlevideo). Manifest HLS/DASH não toca
    no <audio> do navegador — nesse caso preferimos falhar e deixar a onda
    tentar o próximo client."""
    if not url:
        return False
    low = (proto or "").lower()
    if "m3u8" in low or "dash" in low or "manifest" in low:
        return False
    if ".m3u8" in url or "/manifest/" in url or url.endswith(".mpd"):
        return False
    return True

def _audio_alts(fmts, chosen: str) -> list:
    """Até 2 URLs de áudio direto ALTERNATIVAS (outros itags) da mesma extração.
    O 403 do googlevideo às vezes vale só para um formato (SABR trava o opus e
    libera o m4a, p.ex.) — ter um plano B do MESMO client evita re-extração."""
    out, seen = [], set()
    for f in fmts or []:
        fu = f.get("url") or ""
        fp = (f.get("protocol") or "").split("+")[0]
        if not fu or fu == chosen:
            continue
        if f.get("vcodec") not in (None, "none") or f.get("acodec") in (None, "none"):
            continue
        if fp not in ("https", "http") or not _is_direct_media(fu, fp):
            continue
        m = re.search(r"[?&]itag=(\d+)", fu)
        k = m.group(1) if m else fu[:80]
        if k in seen:
            continue
        seen.add(k)
        out.append((f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0, fu))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [u for _, _, u in out[:2]]

def _extract_one(video_id: str, clients, ejs: bool | None = None) -> dict:
    opts = _base_ydl_opts(ejs)
    opts["format"] = "bestaudio[ext=m4a]/bestaudio"
    if clients:
        opts["extractor_args"]["youtube"]["player_client"] = clients
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    if not info:
        raise RuntimeError(f"sem dados ({_label(clients)})")
    hdrs = info.get("http_headers") or {}
    url = info.get("url") or ""
    if info.get("vcodec") in (None, "none") and _is_direct_media(url, info.get("protocol") or ""):
        return {"url": url, "headers": hdrs, "client": _label(clients),
                "alts": _audio_alts(info.get("formats"), url)}
    # O formato escolhido veio como manifest (HLS/DASH) ou vídeo+áudio: procura áudio direto.
    cands = []
    for f in info.get("formats") or []:
        fu = f.get("url") or ""
        fp = (f.get("protocol") or "").split("+")[0]
        if f.get("vcodec") not in (None, "none"):
            continue
        if f.get("acodec") in (None, "none"):
            continue
        if fp not in ("https", "http") or not _is_direct_media(fu, fp):
            continue
        cands.append(f)
    if not cands:
        raise RuntimeError(f"sem áudio direto disponível ({_label(clients)})")
    cands.sort(key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0), reverse=True)
    f = cands[0]
    return {"url": f["url"], "headers": f.get("http_headers") or hdrs, "client": _label(clients),
            "alts": _audio_alts(cands[1:], f["url"])}

# ---------- Faixa rápida: InnerTube direto (VISIONOS) ----------
# Medido nesta máquina (dez/2026): uma chamada a /youtubei/v1/player com o client VISIONOS
# e um visitorData devolve URLs de áudio em ~0,15s (5 de 5 vídeos; CDN 206), contra 6–9s da
# extração completa do yt-dlp, que acaba usando ESSE MESMO client depois de baixar a página.
# Sem visitorData o YouTube responde "bot" (LOGIN_REQUIRED). O android_vr, usado antes aqui,
# passou a dar 403 no CDN. Se falhar, segue o caminho de sempre. Desliga: DIRECT_INNERTUBE=0.
DIRECT_INNERTUBE = os.environ.get("DIRECT_INNERTUBE", "1") != "0"
def _direct_client_cfg() -> tuple[dict, int]:
    """Config do client vinda do yt-dlp instalado (atualiza junto com ele); fixa só se sumir."""
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
        c = INNERTUBE_CLIENTS["visionos"]
        return dict(c["INNERTUBE_CONTEXT"]["client"]), int(c["INNERTUBE_CONTEXT_CLIENT_NAME"])
    except Exception:
        return ({"clientName": "VISIONOS", "clientVersion": "1.02", "deviceMake": "Apple",
                 "deviceModel": "RealityDevice17,1", "osName": "visionOS", "osVersion": "26.5.23O471", "hl": "en",
                 "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
                              "(KHTML, like Gecko) Version/26.0 Safari/605.1.15"}, 101)

_visitor = {"id": None, "at": 0.0}
_visitor_lock = threading.Lock()

def _visitor_data(renew: bool = False) -> str | None:
    """Identificação anônima de visitante (cache de 6h; renovada quando o YouTube recusa)."""
    with _visitor_lock:
        age = time.time() - _visitor["at"]
        if _visitor["id"] and age < 6 * 3600 and not (renew and age > 60):
            return _visitor["id"]
        try:
            r = session.get("https://www.youtube.com/sw.js_data", timeout=(3, 5),
                            proxies={"https": YT_PROXY} if YT_PROXY else None)
            m = re.search(r'"(Cg[A-Za-z0-9_%\-=]{20,})"', r.text)
            if m:
                _visitor.update(id=m.group(1), at=time.time())
        except Exception:
            pass
        return _visitor["id"]

_direct_hist: collections.deque = collections.deque(maxlen=12)   # True/False dos últimos resultados
_direct_last_probe = [0.0]
_direct_lock = threading.Lock()

def _direct_wanted() -> bool:
    """Usa a faixa rápida enquanto ela acerta; com taxa < 25% (≥8 amostras) só sonda a cada 60s."""
    if not DIRECT_INNERTUBE:
        return False
    with _direct_lock:
        n = len(_direct_hist)
        if n >= 8 and sum(_direct_hist) / n < 0.25:
            if time.time() - _direct_last_probe[0] < 60.0:
                return False
            _direct_last_probe[0] = time.time()
        return True

def _direct_note(ok: bool):
    with _direct_lock:
        _direct_hist.append(bool(ok))

def _extract_direct(video_id: str, renew: bool = False) -> dict:
    client, client_id = _direct_client_cfg()
    ua = client.get("userAgent") or UA
    visitor = _visitor_data(renew)
    if visitor:
        client["visitorData"] = visitor
    r = session.post(
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
        json={"context": {"client": client}, "videoId": video_id, "contentCheckOk": True, "racyCheckOk": True},
        headers={"User-Agent": ua, "X-YouTube-Client-Name": str(client_id),
                 "X-YouTube-Client-Version": client.get("clientVersion", ""), "X-Goog-Visitor-Id": visitor or ""},
        timeout=(3, 5), proxies={"https": YT_PROXY} if YT_PROXY else None)
    d = r.json()
    st = (d.get("playabilityStatus") or {}).get("status")
    fmts = [f for f in ((d.get("streamingData") or {}).get("adaptiveFormats") or [])
            if str(f.get("mimeType", "")).startswith("audio/") and f.get("url")
            and (f.get("audioTrack") or {}).get("audioIsDefault", True)     # nada de dublagem
            and not f.get("isDrc")]
    if st == "LOGIN_REQUIRED" and not renew:
        return _extract_direct(video_id, renew=True)        # visitorData velho: tenta 1x com um novo
    if st != "OK" or not fmts:
        raise RuntimeError(f"direto: {st or r.status_code}")
    # m4a (aac) toca em qualquer navegador (Safari não toca opus/webm); depois maior bitrate
    fmts.sort(key=lambda f: ("mp4" in str(f.get("mimeType", "")), f.get("bitrate") or 0), reverse=True)
    return {"url": fmts[0]["url"], "headers": {"User-Agent": ua}, "client": "direto",
            "alts": [f["url"] for f in fmts[1:3]]}

def _extract(video_id: str, avoid=(), urgent: bool = False) -> dict:
    avoid = set(avoid)
    # evita clients marcados como ruins para este vídeo (403 recente no stream)
    _full = _clients_full()   # web_safari/tv só entram com cookies (gemini 3.8, log real)
    clients_list = [c for c in _full if _label(c) not in avoid] or list(_full)
    clients_list, de_folga = _client_healthy(clients_list)
    if de_folga:
        print(f"ℹ️ {video_id}: clients de folga nesta rodada: {', '.join(de_folga)}")
    if not clients_list:            # teoricamente impossível (sondagem libera 1x); por segurança
        clients_list = list(_full)
    # quem a sondagem mediu mais rápido vai na frente, e o último validado sem 403 no CDN vence empates
    clients_list = _prefer_last_ok(_ordered_clients(clients_list))
    errors = []
    start = time.time()
    if "direto" not in avoid and not (urgent and video_id not in _wanted) and _direct_wanted():
        try:
            data = _extract_direct(video_id)
            _direct_note(True)
            print(f"⚡ URL de {video_id} via faixa rápida em {time.time() - start:.2f}s")
            return data
        except Exception as e:
            _direct_note(False)
            errors.append(str(e)[:120])
    wave_n = max(1, min(4, int(SETTINGS.get("race_wave") or RACE_WAVE)))
    wave_to = max(5, min(90, int(SETTINGS.get("extract_timeout") or EXTRACT_TIMEOUT)))
    # 1ª onda = UM client só (o mais rápido medido). Medido nesta máquina: 3
    # clients em paralelo gastam 13,9s onde 1 gasta 8,9s, porque o YouTube
    # serializa pedidos do MESMO vídeo e o PO token/Deno disputa CPU. O
    # paralelismo continua valendo — mas como RESGATE (ondas seguintes), não
    # como caminho crítico, onde ele só atrasa o primeiro byte.
    resto = clients_list[1:]
    passo = max(1, wave_n - 1) if wave_n > 1 else 1
    waves = [clients_list[:1]] + ([resto[i:i + passo] for i in range(0, len(resto), passo)] if resto else [])
    deadline = start + TOTAL_EXTRACT_TIMEOUT
    for wi, wave in enumerate(waves):
        # ninguém está mais pedindo este vídeo? larga esta antes de gastar mais rede
        # (com vários aparelhos, só cancela quando o vídeo ficou sem pedido ativo)
        if urgent and video_id not in _wanted:
            errors.append("cancelado: ninguém está mais pedindo este vídeo")
            break
        remaining = deadline - time.time()
        if remaining <= 0:
            errors.append("tempo esgotado")
            break
        # teto de 18s na 1ª onda evita abandonar uma extração quase pronta (12–15s)
        # e disparar a 2ª onda em paralelo competindo por Deno/YouTube
        teto = wave_to if (wi or _EJS.get("needed")) else min(wave_to, 18)
        futs = {_extract_pool.submit(_extract_one_adaptive, video_id, c): c for c in wave}
        try:
            for f in cf.as_completed(futs, timeout=min(teto, remaining)):
                try:
                    data = f.result()
                    print(f"✅ URL de {video_id} via {data['client']} em {time.time() - start:.2f}s")
                    return data
                except Exception as e:
                    errors.append(f"{_label(futs[f])}: {str(e)[:160]}")
                    _client_mark_fail(_label(futs[f]))
                    print(f"⚠️ {_label(futs[f])} falhou para {video_id}: {str(e)[:140]}")
        except cf.TimeoutError:
            errors.append(f"timeout ({','.join(_label(c) for c in wave)})")
    raise RuntimeError(" | ".join(errors) or "falha desconhecida")

def get_stream_data(video_id: str, force: bool = False, avoid=(),
                    ignore_cooldown: bool = False, urgent: bool = False) -> dict:
    now = time.time()
    avoid = set(avoid)
    # Com 'avoid' (renovação pós-403) o cache é ignorado: a URL guardada é
    # justamente a do client que acabou de falhar.
    if not force and not avoid:
        with _cache_lock:
            hit = _stream_cache.get(video_id)
        if hit and now - hit[0] < URL_TTL:
            return hit[1]
        # O cooldown de falha existe pra proteger as tentativas DE FUNDO
        # (pré-cache, rádio) de martelar o YouTube. O clique do usuário
        # (urgent=True) NUNCA pode levar 502 instantâneo "aguardando Xs"
        # porque uma tentativa de fundo falhou há 3s: ele espera a extração
        # em andamento (single-flight abaixo) ou tenta de novo na hora.
        if not urgent and not ignore_cooldown:
            with _cache_lock:
                f = _fail_cache.get(video_id)
                if f and now - f[0] < FAIL_COOLDOWN:
                    restante = FAIL_COOLDOWN - (now - f[0])
                    raise RuntimeError(f"[aguardando {restante:.0f}s antes de tentar de novo] {f[1]}")
    # single-flight: se já há extração em andamento do mesmo vídeo, aguarda ela
    # em vez de disparar outra (o prefetch /api/resolve cruzando com /api/stream
    # duplicava o trabalho e dobrava as requisições ao YouTube)
    key = (video_id, tuple(sorted(avoid)))
    with _inflight_lock:
        fut = _inflight.get(key)
        mine = fut is None
        if mine:
            fut = _orch_pool.submit(_extract, video_id, avoid, urgent)
            _inflight[key] = fut
    try:
        data = fut.result()
    except Exception as e:
        if urgent and not mine:
            # o clique pegou carona numa tentativa de FUNDO que falhou: tenta de novo, agora como urgente
            with _inflight_lock:
                if _inflight.get(key) is fut:
                    _inflight.pop(key, None)
            return get_stream_data(video_id, force=force, avoid=avoid, ignore_cooldown=True, urgent=True)
        # cancelamento (troca de música) não é falha do vídeo: não grava cooldown
        if mine and "cancelado" not in str(e):
            with _cache_lock:
                _fail_cache[video_id] = (time.time(), str(e)[:300])
                if len(_fail_cache) > 200:
                    for k_old, _ in sorted(_fail_cache.items(), key=lambda kv: kv[1][0])[:100]:
                        _fail_cache.pop(k_old, None)
        raise
    finally:
        with _inflight_lock:
            if _inflight.get(key) is fut:
                _inflight.pop(key, None)
    with _cache_lock:
        _stream_cache[video_id] = (time.time(), data)
        _fail_cache.pop(video_id, None)
        if len(_stream_cache) > MAX_CACHE:   # limpeza simples dos mais antigos
            for k, _ in sorted(_stream_cache.items(), key=lambda kv: kv[1][0])[:MAX_CACHE // 2]:
                _stream_cache.pop(k, None)
    return data

def _safe_prewarm(vid: str):
    try:
        _wait_if_user_busy()
        data = get_stream_data(vid)
        # Aquece DNS/TCP/TLS do googlevideo AQUI (pré-carga), não no clique: quando
        # o play chegar, o /api/stream reusa a conexão e o 1º byte vem pronto.
        _warm_ttfb(data)
    except Exception:
        pass

def _enqueue_warm(ids: list):
    """Manda pra fila de pré-cache sequencial (respeita os switches do painel)."""
    if not (SETTINGS.get("cache_enabled") and SETTINGS.get("prefetch_next", True)):
        return
    _ensure_warm_worker()
    added = False
    with _warm_cond:
        for v in ids[:50]:
            v = str(v or "")
            if VID_RE.match(v) and v not in _warm_set:
                _warm_set.add(v)
                _warm_q.append(v)
                added = True
        if added:
            _warm_cond.notify_all()

def prewarm(video_ids: list[str]):
    # Enfileira sequencialmente em vez de competir em paralelo com o play atual.
    if not video_ids:
        return
    _enqueue_warm(video_ids)

# Sessão HTTP reaproveitada para os trechos de áudio
session = _mount_ipv4(requests.Session())

# ---------- Cache de áudio em disco (LRU, limite ajustável no painel) ----------
CACHE_DIR = DATA / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")     # formato de videoId do YouTube
UP_RE = re.compile(r"^up_[a-f0-9]{10}$")         # formato de id de arquivo local próprio (upload)
_TRACK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

def _valid_track_id(video_id: str) -> str:
    vid = str(video_id or "")
    if not _TRACK_ID_RE.match(vid):
        raise HTTPException(400, "video_id inválido")
    return vid
UP_DIR = DL_DIR / "upload"
UP_DIR.mkdir(exist_ok=True)

# ---------- Capas (thumbnails) via proxy local ----------
# Serve as capas DO PRÓPRIO SERVIDOR com cache em disco: não depende de
# i.ytimg.com/googleusercontent carregarem no cliente (era o motivo das capas
# falharem no desktop/WebView), acelera as listas e funciona até no offline.
THUMB_DIR = CACHE_DIR / "thumbs"
THUMB_DIR.mkdir(exist_ok=True)

def _thumb_bytes(video_id: str):
    f = THUMB_DIR / f"{video_id}.jpg"
    if f.is_file() and f.stat().st_size > 0:
        return f.read_bytes()
    for url in (f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                f"https://i.ytimg.com/vi/{video_id}/default.jpg"):
        try:
            r = session.get(url, timeout=(4, 8), headers={"User-Agent": UA})
            if r.status_code == 200 and len(r.content) > 500:
                tmp = THUMB_DIR / f"{video_id}.{uuid.uuid4().hex[:6]}.tmp"
                tmp.write_bytes(r.content)
                os.replace(tmp, f)
                return r.content
        except Exception:
            continue
    return None

@app.get("/api/thumb/{video_id}")
def thumb(video_id: str):
    if UP_RE.match(video_id):
        with db() as con:
            rec = con.execute("SELECT art FROM uploads WHERE id=?", (video_id,)).fetchone()
        if rec and rec["art"]:
            p = (DATA / rec["art"]).resolve()
            if p.parent == UP_DIR.resolve() and p.is_file():
                return FileResponse(p, media_type="image/jpeg",
                                    headers={"Cache-Control": "public, max-age=86400"})
        raise HTTPException(404, "upload sem capa embutida")

    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    data = _thumb_bytes(video_id)
    if data is None:
        raise HTTPException(404, "capa não encontrada")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})

_disk_lock = threading.Lock()
_prefetch_lock = threading.Lock()
_prefetch_active: set = set()
_DEFAULT_CACHE_DIR = CACHE_DIR
_cache_touch_mem: dict[str, float] = {}
_cache_touch_lock = threading.Lock()
_CACHE_TOUCH_TTL = 60.0
_last_part_prune = 0.0

def _use_cache_db() -> bool:
    return CACHE_DIR == _DEFAULT_CACHE_DIR

def _cache_paths(vid: str):
    return CACHE_DIR / f"{vid}.audio", CACHE_DIR / f"{vid}.meta.json"

def _cache_db_upsert(vid: str, m: dict):
    if not _use_cache_db():
        return
    try:
        now = time.time()
        with db() as con:
            con.execute(
                """INSERT INTO cache_entries (video_id, content_type, size, created, at, title, artist, client)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(video_id) DO UPDATE SET
                       content_type=excluded.content_type,
                       size=excluded.size,
                       created=excluded.created,
                       at=excluded.at,
                       title=COALESCE(NULLIF(excluded.title, ''), cache_entries.title),
                       artist=COALESCE(NULLIF(excluded.artist, ''), cache_entries.artist),
                       client=COALESCE(NULLIF(excluded.client, ''), cache_entries.client)""",
                (vid, str(m.get("content_type") or "audio/mp4"), int(m.get("size") or 0),
                 float(m.get("created") or m.get("at") or now), float(m.get("at") or now),
                 str(m.get("title") or ""), str(m.get("artist") or ""), str(m.get("client") or ""))
            )
    except Exception:
        pass

def _cache_db_delete(vid: str):
    if not _use_cache_db():
        return
    try:
        with db() as con:
            con.execute("DELETE FROM cache_entries WHERE video_id=?", (vid,))
    except Exception:
        pass

def _cache_sync_db():
    """Sincroniza .meta.json existentes no disco para a tabela cache_entries no arranque."""
    if not _use_cache_db():
        return
    try:
        rows = []
        for meta_p in CACHE_DIR.glob("*.meta.json"):
            vid = meta_p.name[:-len(".meta.json")]
            audio, _ = _cache_paths(vid)
            if not audio.is_file():
                meta_p.unlink(missing_ok=True)
                continue
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                sz = audio.stat().st_size
                if sz <= 0 or int(m.get("size") or 0) != sz:
                    meta_p.unlink(missing_ok=True)
                    continue
                now = time.time()
                rows.append((
                    vid, str(m.get("content_type") or "audio/mp4"), sz,
                    float(m.get("created") or m.get("at") or now),
                    float(m.get("at") or now),
                    str(m.get("title") or ""), str(m.get("artist") or ""), str(m.get("client") or "")
                ))
            except Exception:
                meta_p.unlink(missing_ok=True)
        if rows:
            with db() as con:
                con.executemany(
                    """INSERT OR REPLACE INTO cache_entries
                       (video_id, content_type, size, created, at, title, artist, client)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows
                )
    except Exception:
        pass

_cache_sync_db()

def _cache_write_meta(vid: str, m: dict):
    _, meta_p = _cache_paths(vid)
    tmp = CACHE_DIR / f"{vid}.{uuid.uuid4().hex[:6]}.mtmp"
    tmp.write_text(json.dumps(m), encoding="utf-8")
    os.replace(tmp, meta_p)
    _cache_db_upsert(vid, m)

def _cache_lookup(vid: str):
    """Meta válido (áudio existe e o tamanho bate) ou None — se corrompido, apaga."""
    if not VID_RE.match(vid or ""):
        return None
    audio, meta_p = _cache_paths(vid)
    if not audio.is_file():
        meta_p.unlink(missing_ok=True)
        _cache_db_delete(vid)
        return None
    try:
        actual_sz = audio.stat().st_size
        if actual_sz <= 0:
            raise ValueError("arquivo vazio")
    except Exception:
        return None
    if _use_cache_db():
        try:
            with db() as con:
                r = con.execute(
                    "SELECT video_id, content_type, size, created, at, title, artist, client FROM cache_entries WHERE video_id=?",
                    (vid,)
                ).fetchone()
            if r and int(r["size"] or 0) == actual_sz:
                return dict(r)
        except Exception:
            pass
    if not meta_p.is_file():
        _cache_db_delete(vid)
        return None
    try:
        m = json.loads(meta_p.read_text(encoding="utf-8"))
        if int(m.get("size") or 0) != actual_sz:
            raise ValueError("tamanho divergente")
        _cache_db_upsert(vid, m)
        return m
    except Exception:
        try:
            meta_p.unlink(missing_ok=True)
        except Exception:
            pass
        _cache_db_delete(vid)
        return None

def _cache_limit_bytes() -> int:
    return max(50, int(SETTINGS.get("cache_limit_mb") or 512)) * 1024 * 1024

def _cache_evict():
    """Apaga itens até caber no limite. Com o cache INTELIGENTE ligado, a ordem de
    saída não é só "o mais antigo": cada repetição prorroga a permanência (música
    que você volta a ouvir fica) e favoritos só saem em último caso. Limpa órfãos."""
    global _last_part_prune
    limit = _cache_limit_bytes()
    smart = bool(SETTINGS.get("smart_cache", True))
    now = time.time()

    with _disk_lock:
        prune_parts = (now - _last_part_prune) > 300
        if prune_parts:
            _last_part_prune = now

    if prune_parts:
        for junk in CACHE_DIR.glob("*.part"):
            try:
                if now - junk.stat().st_mtime > 3600:
                    junk.unlink()
            except Exception:
                pass

    entries = []   # (vid, sz, at, audio, meta_p)
    total = 0

    if _use_cache_db():
        try:
            with db() as con:
                row_sum = con.execute("SELECT COALESCE(SUM(size), 0), COUNT(*) FROM cache_entries").fetchone()
                total_db, cnt_db = int(row_sum[0] or 0), int(row_sum[1] or 0)
            if cnt_db == 0 and any(CACHE_DIR.glob("*.meta.json")):
                _cache_sync_db()
                with db() as con:
                    row_sum = con.execute("SELECT COALESCE(SUM(size), 0), COUNT(*) FROM cache_entries").fetchone()
                    total_db = int(row_sum[0] or 0)
            if total_db <= limit:
                return
            with db() as con:
                db_rows = con.execute("SELECT video_id, size, at FROM cache_entries").fetchall()
            stale = []
            for r in db_rows:
                vid = r["video_id"]
                audio, meta_p = _cache_paths(vid)
                if not audio.is_file():
                    meta_p.unlink(missing_ok=True)
                    stale.append(vid)
                    continue
                sz = int(r["size"] or 0) or audio.stat().st_size
                at = float(r["at"] or 0)
                total += sz
                entries.append((vid, sz, at, audio, meta_p))
            if stale:
                with db() as con:
                    con.executemany("DELETE FROM cache_entries WHERE video_id=?", [(v,) for v in stale])
            if total <= limit:
                return
        except Exception:
            entries = []
            total = 0

    if not entries and not _use_cache_db():
        for meta_p in CACHE_DIR.glob("*.meta.json"):
            vid = meta_p.name[:-len(".meta.json")]
            audio, _ = _cache_paths(vid)
            if not audio.is_file():
                meta_p.unlink(missing_ok=True)
                continue
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                sz = audio.stat().st_size
                at = float(m.get("at") or 0)
                total += sz
                entries.append((vid, sz, at, audio, meta_p))
            except Exception:
                meta_p.unlink(missing_ok=True)
        if total <= limit:
            return

    if not entries:
        return

    favs, plays_map = set(), {}
    if smart:
        try:
            with db() as con:
                favs = {r[0] for r in con.execute("SELECT DISTINCT video_id FROM favorites ORDER BY added_at DESC LIMIT 500")}
                plays_map = {r[0]: int(r[1] or 0) for r in con.execute("SELECT video_id, n FROM plays")}
        except Exception:
            favs, plays_map = set(), {}

    scored = [
        (at + (min(int(plays_map.get(vid, 0)), 48) * 3 * 3600 if smart else 0), at, vid, audio, meta_p, sz)
        for vid, sz, at, audio, meta_p in entries
    ]

    evicted_vids = []
    with _disk_lock:
        dead = set()

        def _kill(e):
            nonlocal total
            try:
                e[3].unlink(missing_ok=True)
                e[4].unlink(missing_ok=True)
            except Exception:
                pass
            total -= e[5]
            dead.add(e[2])
            evicted_vids.append(e[2])

        # passada 1: não-favoritos (mais antigos primeiro, já com o bônus de replay)
        pool = [e for e in scored if not (smart and e[2] in favs)]
        for e in sorted(pool, key=lambda x: x[0]):
            if total <= limit:
                break
            _kill(e)
        # passada 2: mesmo favorito sai se NADA mais resolver (mais antigo primeiro)
        if total > limit:
            for e in sorted([e for e in scored if e[2] not in dead], key=lambda x: x[1]):
                if total <= limit:
                    break
                _kill(e)

    if evicted_vids:
        with _cache_touch_lock:
            for v in evicted_vids:
                _cache_touch_mem.pop(v, None)
        if _use_cache_db():
            try:
                with db() as con:
                    con.executemany("DELETE FROM cache_entries WHERE video_id=?", [(v,) for v in evicted_vids])
            except Exception:
                pass

def _cache_plan(resp, rng):
    """(tamanho_esperado, content_type) se a resposta puder virar arquivo de cache."""
    if not SETTINGS.get("cache_enabled"):
        return None
    try:
        if resp.headers.get("Content-Encoding"):
            return None                       # comprimida: o tamanho não confere
        ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ct and not ct.startswith("audio/"):
            return None
        if resp.status_code not in (200, 206):
            return None
        expected = int(resp.headers.get("Content-Length") or 0)
        if resp.status_code == 206:
            # Só entra no cache o que é o ARQUIVO INTEIRO. Antes bastava começar em 0:
            # um pedido `Range: bytes=0-2047` do <audio> (o navegador sempre manda
            # Range!) gravava 2 KB como se fossem a música toda — o cache envenenava
            # e a faixa "parava" em 1 segundo nas próximas vezes. Reproduzido.
            cr = re.match(r"^bytes (\d+)-(\d+)/(\d+)$",
                          (resp.headers.get("Content-Range") or "").strip())
            if not cr:
                return None
            _start, _end, _total = (int(x) for x in cr.groups())
            if _start != 0 or _end != _total - 1 or expected != _total:
                return None                   # recorte do meio: nada de cache
        if expected <= 0 or expected > _cache_limit_bytes():
            return None
        if rng:
            m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
            if not m:
                return None
            a, b = m.groups()
            if a == "" and b:
                return None                   # "N últimos bytes" não vira cache
            if a and int(a) != 0:
                return None                   # pediu o meio do arquivo: nada de cache
        return (expected, ct or "audio/mp4")
    except Exception:
        return None

def _cache_promote(vid: str, tmp: Path, n: int, ct: str,
                   title: str = "", artist: str = "", client: str = "") -> bool:
    """.part completo → arquivo final + meta (atômico)."""
    try:
        if client != "tidal-hifi":
            cur = _cache_lookup(vid)
            if cur and cur.get("client") == "tidal-hifi":
                tmp.unlink(missing_ok=True)
                return True
        audio, _ = _cache_paths(vid)
        with _disk_lock:
            os.replace(tmp, audio)
            now = time.time()
            _cache_write_meta(vid, {"video_id": vid, "content_type": ct, "size": n,
                                    "created": now, "at": now, "title": title or "",
                                    "artist": artist or "", "client": client or ""})
        _cache_evict()
        return True
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False

def _cache_store(vid: str, resp, expected: int, ct: str,
                 title: str = "", artist: str = "", client: str = "") -> bool:
    """Baixa a resposta inteira para o cache (usado pelo pré-carregamento)."""
    tmp = CACHE_DIR / f"{vid}.{uuid.uuid4().hex[:8]}.part"
    try:
        n = 0
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if chunk:
                    f.write(chunk)
                    n += len(chunk)
        if n != expected:
            tmp.unlink(missing_ok=True)
            return False
        return _cache_promote(vid, tmp, n, ct, title=title, artist=artist, client=client)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False

def _serve_file(p: Path, rng):
    """Serve um arquivo de áudio do disco com suporte a Range (seek incluído)."""
    ctype = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".webm": "audio/webm",
             ".opus": "audio/ogg", ".ogg": "audio/ogg", ".oga": "audio/ogg",
             ".flac": "audio/flac", ".wav": "audio/wav", ".mp4": "audio/mp4",
             }.get(p.suffix.lower(), "audio/mpeg")
    size = p.stat().st_size
    start, end, status = 0, size - 1, 200
    if rng:
        mt = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if not mt:
            return None
        a, b = mt.groups()
        if a == "" and b == "":
            return None
        if a == "":
            start = max(0, size - int(b))
        else:
            start = int(a)
            if start >= size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            end = int(b) if b else size - 1
        end = min(end, size - 1)
        status = 206
    length = end - start + 1
    headers = {
        "Content-Type": ctype,
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _dl_iter():
        with open(p, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    return StreamingResponse(_dl_iter(), status_code=status, headers=headers)

def _serve_from_download(video_id: str, rng):
    """Música baixada = biblioteca local: serve o MP3/m4a DIRETO do disco,
    sem YouTube e sem gastar cache (estilo Koel/Navidrome). None = sem download."""
    p = _dl_index_get(video_id)
    if p is None:
        return None
    return _serve_file(p, rng)

def _serve_from_cache(vid: str, rng):
    """Responde do cache local com suporte a Range; None = cache miss."""
    if not SETTINGS.get("cache_enabled"):
        return None
    m = _cache_lookup(vid)
    if not m:
        return None
    audio, _ = _cache_paths(vid)
    size = int(m["size"])
    start, end, status = 0, size - 1, 200
    if rng:
        mt = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if not mt:
            return None
        a, b = mt.groups()
        if a == "" and b == "":
            return None
        if a == "":
            start = max(0, size - int(b))
        else:
            start = int(a)
            if start >= size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            end = int(b) if b else size - 1
        end = min(end, size - 1)
        status = 206
    length = end - start + 1
    headers = {
        "Content-Type": m.get("content_type") or "audio/mp4",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _disk_iter():
        with open(audio, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    now_t = time.time()
    should_touch = False
    with _cache_touch_lock:
        if now_t - _cache_touch_mem.get(vid, 0.0) >= _CACHE_TOUCH_TTL:
            _cache_touch_mem[vid] = now_t
            should_touch = True
    if should_touch:
        def _touch():
            try:
                with _disk_lock:
                    ap, mp = _cache_paths(vid)
                    if not ap.is_file():
                        return
                    if mp.is_file():
                        m2 = dict(m)
                        m2["at"] = now_t
                        tmp = CACHE_DIR / f"{vid}.{uuid.uuid4().hex[:6]}.mtmp"
                        tmp.write_text(json.dumps(m2), encoding="utf-8")
                        os.replace(tmp, mp)
                    if _use_cache_db():
                        with db() as con:
                            con.execute("UPDATE cache_entries SET at=? WHERE video_id=?", (now_t, vid))
            except Exception:
                pass
        threading.Thread(target=_touch, daemon=True).start()
    return StreamingResponse(_disk_iter(), status_code=status, headers=headers)

def _prefetch_audio(vid: str, title: str = "", artist: str = ""):
    """Pré-baixa a próxima faixa da fila para o cache (não bloqueia o play atual)."""
    if not VID_RE.match(vid or ""):
        return
    with _prefetch_lock:
        if vid in _prefetch_active:
            return
        _prefetch_active.add(vid)
    try:
        if _cache_lookup(vid):
            return
        upstream, data = open_upstream(vid, None)
        for alt in list((data.get("alts") or []))[:2]:
            if upstream.status_code < 400:
                break
            upstream.close()
            upstream, data = open_upstream(vid, None, data=data, alt_url=alt)
        if upstream.status_code >= 400:
            st = upstream.status_code
            c = (data or {}).get("client", "")
            upstream.close()
            _mark_bad_client(vid, c)
            if st in (403, 410, 429) and c:
                _client_mark_fail(c)
                with _health_lock:
                    _CLIENT_MS.pop(c, None)
                    if _last_ok.get("label") == c:
                        _last_ok["label"] = None
            with _cache_lock:
                cur = _stream_cache.get(vid)
                if cur is not None and cur[1] is data:
                    _stream_cache.pop(vid, None)
            upstream, data = open_upstream(vid, None, force=True, avoid=_bad_clients_for(vid))
        try:
            if upstream.status_code < 400:
                _record_cdn_ok((data or {}).get("client", ""))
            plan = _cache_plan(upstream, None)
            if plan:
                expected, ct = plan
                if _cache_store(vid, upstream, expected, ct,
                                title=title, artist=artist, client=data.get("client", "")):
                    print(f"💾 Pré-cache de {vid} concluído ({expected / 1048576:.1f} MB)")
        finally:
            upstream.close()
    except Exception as e:
        print(f"⚠️ Pré-cache de {vid} falhou: {str(e)[:120]}")
    finally:
        with _prefetch_lock:
            _prefetch_active.discard(vid)

# ---------- Fila de pré-cache sequencial (leitura à frente da fila) ----------
# O painel já pré-baixa a próxima faixa; aqui vai uma fila em ORDEM para quando
# o usuário está ouvindo uma playlist: as próximas N vão entrando no disco uma
# por vez — quando a música atual acaba, a seguinte já está lida do cache.
_warm_q: list = []
_warm_set: set = set()
_warm_lock = threading.Lock()
_warm_cond = threading.Condition(_warm_lock)
_warm_worker_on = False

def _ensure_warm_worker():
    global _warm_worker_on
    with _warm_cond:
        if _warm_worker_on:
            return
        _warm_worker_on = True
    threading.Thread(target=_warm_worker, daemon=True).start()

def _warm_worker():
    while True:
        with _warm_cond:
            while not _warm_q:
                _warm_set.clear()
                _warm_cond.wait()
            vid = _warm_q.pop(0)
        try:
            _wait_if_user_busy()
            _prefetch_audio(vid)   # pula sozinho os que já estão no cache
        except Exception:
            pass

# ---------- Cache inteligente (aprende o que você ouve e protege o que você ama) ----------
# plays     → quantas vezes cada faixa tocou (base da eviction esperta)
# next_map  → transições "quem costuma vir depois de quem" (aprendido com suas trocas de faixa)
# sessão    → quanto o cache te poupou de YouTube agora
_last_stream_lock = threading.Lock()
_user_last_stream: dict[int, tuple[str, float]] = {}   # uid -> (video_id, timestamp)
_stats_lock = threading.Lock()
_session_stats = {"cache": 0, "net": 0, "bytes": 0}

def _count_play(video_id: str):
    """Sobe o contador de reproduções (a eviction inteligente usa pra decidir quem fica)."""
    try:
        with db() as con:
            # upsert atômico: duas abas tocando juntas não perdem incremento
            con.execute("""INSERT INTO plays(video_id, n, last_at) VALUES (?,1,CURRENT_TIMESTAMP)
                           ON CONFLICT(video_id) DO UPDATE SET n = n + 1, last_at = CURRENT_TIMESTAMP""",
                        (video_id,))
    except Exception:
        pass

def _bump_next(prev_id: str, next_id: str, user_id: int = 1, title: str = "", artist: str = "", thumbnail: str = ""):
    """Anota a transição prev→next isolada por usuário, persistindo metadados duradouros."""
    try:
        with db() as con:
            if not title:
                h = con.execute("SELECT title, artist, thumbnail FROM history WHERE user_id=? AND video_id=? LIMIT 1",
                                (user_id, next_id)).fetchone()
                if h:
                    title, artist, thumbnail = h["title"] or "", h["artist"] or "", h["thumbnail"] or ""
            con.execute("""INSERT INTO next_map(user_id, prev_id, next_id, title, artist, thumbnail, n, updated_at)
                           VALUES (?,?,?,?,?,?,1,CURRENT_TIMESTAMP)
                           ON CONFLICT(user_id, prev_id, next_id) DO UPDATE SET
                               n = n + 1,
                               title = COALESCE(NULLIF(excluded.title, ''), next_map.title),
                               artist = COALESCE(NULLIF(excluded.artist, ''), next_map.artist),
                               thumbnail = COALESCE(NULLIF(excluded.thumbnail, ''), next_map.thumbnail),
                               updated_at = CURRENT_TIMESTAMP""",
                        (user_id, prev_id, next_id, title, artist, thumbnail))
    except Exception:
        pass

def _smart_warm_after(video_id: str, user_id: int = 1):
    """Pré-guarda no cache o que costuma vir DEPOIS desta faixa — priorizando o perfil do usuário."""
    if not SETTINGS.get("learn_next", True) or not SETTINGS.get("cache_enabled") \
            or not SETTINGS.get("prefetch_next", True):
        return
    try:
        with db() as con:
            rows = con.execute("SELECT next_id FROM next_map WHERE user_id=? AND prev_id=? ORDER BY n DESC LIMIT 6",
                               (user_id, video_id)).fetchall()
            if not rows:
                rows = con.execute("SELECT next_id FROM next_map WHERE prev_id=? ORDER BY n DESC LIMIT 6",
                                   (video_id,)).fetchall()
    except Exception:
        return
    picked = 0
    for r in rows:
        if picked >= 2:
            break
        nid = r["next_id"]
        if not VID_RE.match(nid or "") or nid == video_id or _cache_lookup(nid):
            continue
        with _warm_lock:
            if nid in _warm_set:
                continue
            _warm_set.add(nid)
            _warm_q.append(nid)
        picked += 1
    if picked:
        _ensure_warm_worker()
        print(f"🧠 cache inteligente: depois de {video_id} você costuma ouvir {picked} faixa(s) — já tô guardando")

def _session_serve(kind: str, nbytes: int = 0):
    """Conta quem foi servido por onde ('cache' = disco local, 'net' = YouTube) + bytes poupados."""
    with _stats_lock:
        _session_stats[kind] = _session_stats.get(kind, 0) + 1
        if kind != "net":
            _session_stats["bytes"] += max(0, nbytes)

def open_upstream(video_id: str, range_header, force: bool = False,
                  avoid=(), ignore_cooldown: bool = False, urgent: bool = False,
                  data: dict | None = None, alt_url: str | None = None):
    """data/alt_url: reutiliza uma extração já feita (mesmo client) e/ou busca um
    formato alternativo dela — evita nova extração só pra trocar de itag."""
    if data is None:
        data = get_stream_data(video_id, force=force, avoid=avoid,
                               ignore_cooldown=ignore_cooldown, urgent=urgent)
    headers = {"User-Agent": UA, **(data.get("headers") or {})}
    if range_header:
        headers["Range"] = range_header
    target = alt_url or data["url"]
    proxies = {"https": YT_PROXY} if YT_PROXY else None
    resp = session.get(target, headers=headers, stream=True,
                       timeout=(5, 30), proxies=proxies)
    # Alguns streams do googlevideo (ex.: TVHTML5 itag=140) rejeitam "Range: bytes=0-"
    # com 403 mas entregam 200 OK sem Range — satisfaz igualmente pedidos do byte 0.
    if resp.status_code == 403 and range_header and re.match(r"^bytes=0-$", range_header.strip(), re.I):
        resp.close()
        headers.pop("Range", None)
        resp = session.get(target, headers=headers, stream=True,
                           timeout=(5, 30), proxies=proxies)
    elif resp.status_code == 403 and not range_header:
        resp.close()
        headers["Range"] = "bytes=0-"
        resp = session.get(target, headers=headers, stream=True,
                           timeout=(5, 30), proxies=proxies)
    return resp, data

def _redact(s: str) -> str:
    """Tira de uma mensagem de erro o que não deve sair do servidor: credenciais de proxy
    (http://usuario:senha@host) e caminhos locais (pasta do app, dados e home)."""
    s = re.sub(r"(://)[^/\s:@]+:[^/\s@]+@", r"\1***:***@", str(s))
    for pth in sorted({str(BASE), str(DATA), str(Path.home())}, key=len, reverse=True):   # o mais específico primeiro
        if pth and len(pth) > 3:
            s = s.replace(pth, "<app>").replace(pth.replace("\\", "/"), "<app>")
    return s

def _is_admin_req(request) -> bool:
    try:
        return bool(_current_user(request).get("is_admin"))
    except Exception:
        return False

def _friendly_error(e: Exception, admin: bool = False) -> str:
    """Mensagem de erro para o CLIENTE. O detalhe completo vai para o log do servidor;
    convidados recebem texto genérico, e só o admin vê o erro (já sem segredos) + dicas
    de console (pip/cookies/proxy)."""
    s = str(e)
    low = s.lower()
    print(f"⚠️ erro: {_redact(s)[:300]}")
    fmt = "requested format" in low or "reloaded" in low
    bot = "sign in to confirm" in low or "bot" in low
    if not admin:
        if fmt:
            return "O YouTube mudou algo e o servidor precisa atualizar o yt-dlp. Avise o dono do servidor."
        if bot:
            return "O YouTube limitou este servidor por enquanto. Tente de novo em alguns minutos."
        return "Não foi possível processar agora. Tente de novo em instantes."
    extra = ""
    if fmt:
        extra = ("\n\n💡 O YouTube mudou algo do lado dele e o yt-dlp precisa de uma versão mais nova.\n"
                 "    Resolva com:  pip install -U yt-dlp\n"
                 "    (ou inicie o app com AUTO_UPDATE_YTDLP=1 para atualizar sozinho)")
    elif bot:
        extra = ("\n\n💡 O YouTube está desconfiando do seu IP. Opções:\n"
                 "    1) USE_COOKIES=1 com um cookies.txt exportado do seu navegador\n"
                 "    2) YT_PROXY=http://host:porta para sair por outro IP")
    return (_redact(s) + extra)[:600]

# ---------- Busca ----------
SEARCH_LIMIT = 10
SEARCH_TIMEOUT = 10    # era 20: YTMusic travando custava 20s ANTES do plano B
SEARCH_TTL = 600
_mem_cache_lock = threading.Lock()
_search_cache: dict[str, tuple[float, list]] = {}
_search_pool = cf.ThreadPoolExecutor(max_workers=4)   # separado da extração
_ytm_down_until = 0.0   # circuit breaker: YT Music falhando → yt-dlp direto por 5 min

def _do_search(query: str, limit: int):
    # ignore_spelling=False tolera erros de digitação (ex.: "2zdiniz")
    return yt.search(query, filter="songs", limit=limit, ignore_spelling=False)

def _ytdlp_search(query: str, limit: int) -> list:
    """Busca de emergência via yt-dlp caso a API do YouTube Music falhe/esteja bloqueada."""
    opts = _base_ydl_opts()
    opts["extract_flat"] = "in_playlist"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{max(limit, 2)}:{query}", download=False)
        out = []
        for e in (info or {}).get("entries") or []:
            vid = e.get("id")
            if not vid:
                continue
            dur = e.get("duration")
            dur_s = f"{int(dur // 60)}:{int(dur % 60):02d}" if isinstance(dur, (int, float)) and dur else ""
            thumbs = e.get("thumbnails") or []
            thumb = (thumbs[-1].get("url") if thumbs else "") or e.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"
            out.append({
                "videoId": vid,
                "title": e.get("title") or "Sem título",
                "artist": e.get("uploader") or e.get("channel") or "YouTube",
                "channelId": e.get("channel_id") or "",
                "thumbnail": f"/api/thumb/{vid}",
                "duration": dur_s,
            })
        return out[:limit]
    except Exception as e:
        print(f"Erro na busca (yt-dlp): {e}")
        return []

def search_songs(query: str, limit: int = SEARCH_LIMIT):
    global _ytm_down_until, yt
    limit = max(1, min(limit, SEARCH_LIMIT))   # teto duro: 10 resultados, sempre
    key = f"{query.lower().strip()}|{limit}"
    with _mem_cache_lock:
        hit = _search_cache.get(key)
        if hit and time.time() - hit[0] < SEARCH_TTL:
            return hit[1]
    results = None
    if time.time() >= _ytm_down_until:
        try:
            results = _search_pool.submit(_do_search, query, limit).result(timeout=SEARCH_TIMEOUT)
        except Exception as e:
            msg = str(e) or "(sem mensagem)"
            print(f"⚠️ Busca via YouTube Music falhou ({type(e).__name__}: {msg[:120]}); tentando yt-dlp...")
            # circuit breaker: se o YT Music está quebrado, não paga o timeout
            # de novo a cada busca — 5 min direto no plano B (yt-dlp)
            _ytm_down_until = time.time() + 300
            try:
                yt = _new_yt()   # sessão interna pode ter envenenado: instancia nova
            except Exception:
                pass
    if results is None:
        results = _ytdlp_search(query, limit)
    results = results[:limit]   # teto duro: nunca mais do que o pedido (10)
    out = []
    for r in results:
        if not r.get("videoId"):
            continue
        artists = ", ".join(a["name"] for a in r.get("artists", [])) if r.get("artists") else "Desconhecido"
        # YT Music manda o browseId do artista em artists[].id — só serve se for canal (UC…)
        ch_id = next((a.get("id") for a in r.get("artists") or []
                      if isinstance(a, dict) and str(a.get("id") or "").startswith("UC")), "")
        out.append({
            "videoId": r["videoId"], "title": r.get("title"), "artist": artists,
            "channelId": ch_id,
            "thumbnail": f"/api/thumb/{r['videoId']}", "duration": r.get("duration"),
        })
    with _mem_cache_lock:
        _search_cache[key] = (time.time(), out)
        if len(_search_cache) > 200:   # nunca era limpo: crescia sem limite na sessão longa
            for k, _ in sorted(_search_cache.items(), key=lambda kv: kv[1][0])[:100]:
                _search_cache.pop(k, None)
    return out

# ---------- Sugestões de busca (mesma engine de autocomplete do YouTube) ----------
_sugg_cache: dict[str, tuple[float, list]] = {}

@app.get("/api/suggest")
def suggest(q: str = Query(..., min_length=2)):
    q = q.strip()[:80]
    if len(q) < 2:
        return {"items": []}
    key = q.lower()
    with _mem_cache_lock:
        hit = _sugg_cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return {"items": hit[1]}
    items: list = []
    try:
        r = session.get("https://suggestqueries.google.com/complete/search",
                        params={"client": "firefox", "hl": "pt-BR", "ds": "yt", "q": q},
                        headers={"User-Agent": UA}, timeout=5)
        data = r.json()
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
            items = [s for s in data[1] if isinstance(s, str)][:8]
    except Exception:
        pass
    with _mem_cache_lock:
        _sugg_cache[key] = (time.time(), items)
        if len(_sugg_cache) > 300:
            _sugg_cache.clear()
    return {"items": items}

# ---------- Rádio (mix estilo "Start radio" do Metrolist: RD{video_id}) ----------
_radio_cache: dict[str, tuple[float, list]] = {}

def _radio_fetch(video_id: str) -> list:
    # 1º: YT Music (get_watch_playlist): UMA chamada de API (~0.5s) e imune à
    # flakiness da página web do mix — o yt-dlp na URL RD às vezes devolve
    # 0 entradas SEM erro (mix intermitente do YouTube; reproduzido em teste:
    # 26 → 0 → 25 faixas no mesmo minuto). Era a causa da estação vazia.
    try:
        r = yt.get_watch_playlist(video_id, radio=True, limit=26)
        out = []
        for t in (r.get("tracks") or []):
            vid = t.get("videoId")
            if not vid or vid == video_id:      # pula a própria semente
                continue
            d = t.get("duration_seconds")
            dur_s = f"{int(d // 60)}:{int(d % 60):02d}" if isinstance(d, (int, float)) and d else (t.get("duration") or "")
            art = t.get("artist")
            art = art.get("name") if isinstance(art, dict) else (art or "YouTube")
            out.append({"videoId": vid, "title": t.get("title") or "Sem título",
                        "artist": art, "thumbnail": f"/api/thumb/{vid}", "duration": dur_s})
            if len(out) >= 25:
                break
        if out:
            return out
    except Exception as e:
        print(f"⚠️ rádio via YT Music falhou ({str(e)[:100]}); caindo pro yt-dlp…")
    # 2º (fallback): página do mix RD via yt-dlp, como antes
    opts = _base_ydl_opts()
    opts.update({"noplaylist": False, "extract_flat": "in_playlist", "playlistend": 26})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}",
                                download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        vid = e.get("id")
        if not vid or vid == video_id:      # pula a própria semente
            continue
        dur = e.get("duration")
        dur_s = f"{int(dur // 60)}:{int(dur % 60):02d}" if isinstance(dur, (int, float)) and dur else ""
        thumbs = e.get("thumbnails") or []
        thumb = (thumbs[-1].get("url") if thumbs else "") or e.get("thumbnail") \
                or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"
        out.append({"videoId": vid, "title": e.get("title") or "Sem título",
                    "artist": e.get("uploader") or e.get("channel") or "YouTube",
                    "thumbnail": f"/api/thumb/{vid}", "duration": dur_s})
        if len(out) >= 25:
            break
    if not out:
        raise RuntimeError("mix de rádio veio vazio (YouTube intermitente) — tente de novo")
    return out

def _known_blend(tracks: list, seed_id: str, user_id: int = 1, k: int = 4) -> list:
    """Mistura até k faixas que ESTE usuário já conhece (favoritos; se faltar, histórico)."""
    try:
        with db() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT video_id, title, artist, thumbnail FROM favorites WHERE user_id=? ORDER BY RANDOM() LIMIT ?",
                (user_id, k))]
            if len(rows) < k:
                got = {r["video_id"] for r in rows} | {seed_id}
                for r in con.execute(
                    "SELECT video_id, title, artist, thumbnail FROM history WHERE user_id=? ORDER BY RANDOM() LIMIT ?",
                    (user_id, k * 3),
                ):
                    if r["video_id"] not in got:
                        rows.append(dict(r))
                        got.add(r["video_id"])
                    if len(rows) >= k:
                        break
    except Exception:
        return tracks
    have = {t.get("videoId") for t in tracks} | {seed_id}
    out = list(tracks)
    for r in rows:
        vid = r.get("video_id") or ""
        if not VID_RE.match(vid) or vid in have:
            continue
        have.add(vid)
        out.insert(random.randint(0, len(out)),
                   {"videoId": vid, "title": r.get("title") or "", "artist": r.get("artist") or "",
                    "thumbnail": r.get("thumbnail") or "", "duration": "", "known": True})
    return out

@app.get("/api/radio/{video_id}")
def radio(video_id: str, request: Request, known: int = 0):
    """Mix RD da semente. Com ?known=1 mistura faixas do usuário sem vazar entre perfis."""
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    u = _current_user(request)
    known = bool(known)
    with _mem_cache_lock:
        hit = _radio_cache.get(video_id)
    if hit and time.time() - hit[0] < 6 * 3600:
        tracks = _known_blend(hit[1], video_id, user_id=u["id"]) if known else list(hit[1])
        return {"id": f"RD{video_id}", "title": "Rádio", "tracks": tracks, "cached": True}
    try:
        raw_tracks = _pl_pool.submit(_radio_fetch, video_id).result(timeout=75)
    except Exception as e:
        raise HTTPException(502, _friendly_error(e, admin=_is_admin_req(request)))
    with _mem_cache_lock:
        _radio_cache[video_id] = (time.time(), raw_tracks)
        if len(_radio_cache) > 100:
            for k_old, _ in sorted(_radio_cache.items(), key=lambda kv: kv[1][0])[:50]:
                _radio_cache.pop(k_old, None)
    tracks = _known_blend(raw_tracks, video_id, user_id=u["id"]) if known else list(raw_tracks)
    return {"id": f"RD{video_id}", "title": "Rádio", "tracks": tracks, "cached": False}

def row(r): return {k: r[k] for k in r.keys()} if r else None

def track_row(r):
    """Converte linha do banco (video_id) para o formato do frontend (videoId).
    Corrige o bug em que favoritos/histórico/playlists não tocavam."""
    d = row(r)
    if d and "video_id" in d:
        d["videoId"] = d.pop("video_id")
    return d

# ---------- PWA: ícone, manifest (o navegador pede sozinho; sem isso a aba fica "genérica") ----------
# Auto-reparo (restaurado da build 2026-10-20.2 pelo fix glm): os assets ficam
# EMBUTIDOS em base64 e _ensure_assets() recria os arquivos se faltarem —
# servindo só por arquivo (como o zcode deixou), ícone apagado virava 404 eterno.
import base64 as _b64

def _ensure_assets():
    for _name, _b64s in _EMBEDDED_ASSETS.items():
        try:
            _p = BASE / _name
            if not _p.is_file() or _p.stat().st_size == 0:
                _p.write_bytes(_b64.b64decode(_b64s))
        except Exception:
            pass

_ensure_assets()

def _icon_response(size: int, filename: str):
    _ensure_assets()
    f = BASE / filename
    if f.is_file():
        return FileResponse(str(f), media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})
    b64s = _EMBEDDED_ASSETS.get(filename)
    if b64s:
        return Response(content=_b64.b64decode(b64s), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})
    raise HTTPException(404, "ícone não encontrado")

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return _icon_response(192, "icon-192.png")

@app.get("/icon-192.png", include_in_schema=False)
def icon_192(): return _icon_response(192, "icon-192.png")

@app.get("/icon-512.png", include_in_schema=False)
def icon_512(): return _icon_response(512, "icon-512.png")

@app.get("/icon-maskable-512.png", include_in_schema=False)
def icon_maskable(): return _icon_response(512, "icon-maskable-512.png")

@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest(request: Request):
    _ensure_assets()
    f = BASE / "manifest.webmanifest"
    try:
        raw = f.read_text(encoding="utf-8") if f.is_file() else _b64.b64decode(_EMBEDDED_ASSETS["manifest.webmanifest"]).decode("utf-8")
        data = json.loads(raw)
        sk_tok = request.query_params.get("sk") or request.cookies.get("sk") or ""
        key = _pair_key()
        if sk_tok:
            if _safe_eq(sk_tok, key):
                data["start_url"] = f"/?sk={urllib.parse.quote(key, safe='-_.~')}"
            else:
                matched = _get_user_by_token(sk_tok)
                if matched:
                    tok_q = urllib.parse.quote(matched["token"], safe="-_.~")
                    data["start_url"] = f"/?sk={tok_q}"
        return Response(content=json.dumps(data, ensure_ascii=False),
                        media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})
    except Exception:
        fallback = f.read_bytes() if f.is_file() else _b64.b64decode(_EMBEDDED_ASSETS["manifest.webmanifest"])
        return Response(content=fallback, media_type="application/manifest+json",
                        headers={"Cache-Control": "public, max-age=3600"})

@app.get("/sw.js", include_in_schema=False)
def service_worker():
    f = BASE / "static" / "sw.js"
    if not f.is_file():
        raise HTTPException(404, "sw.js não encontrado")
    return FileResponse(str(f), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

@app.get("/static/app.css", include_in_schema=False)
def static_app_css():
    f = BASE / "static" / "app.css"
    if not f.is_file():
        raise HTTPException(404, "app.css não encontrado")
    return FileResponse(str(f), media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

@app.get("/static/app.js", include_in_schema=False)
def static_app_js():
    f = BASE / "static" / "app.js"
    if not f.is_file():
        raise HTTPException(404, "app.js não encontrado")
    return FileResponse(str(f), media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

@app.get("/static/audio_pro.js", include_in_schema=False)
def static_audio_pro_js():
    f = BASE / "static" / "audio_pro.js"
    if not f.is_file():
        raise HTTPException(404, "audio_pro.js não encontrado")
    return FileResponse(str(f), media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

@app.get("/static/ws_remote.js", include_in_schema=False)
def static_ws_remote_js():
    f = BASE / "static" / "ws_remote.js"
    if not f.is_file():
        raise HTTPException(404, "ws_remote.js não encontrado")
    return FileResponse(str(f), media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

@app.get("/static/discover.js", include_in_schema=False)
def static_discover_js():
    f = BASE / "static" / "discover.js"
    if not f.is_file():
        raise HTTPException(404, "discover.js não encontrado")
    return FileResponse(str(f), media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

# ---------- Podcasts & Rádios Ao Vivo (Opentune-inspired) ----------
import discover_service

@app.get("/api/podcasts/search")
def api_podcasts_search(request: Request, q: str = Query(..., min_length=1), limit: int = Query(16, ge=1, le=30)):
    _check_rate_limit(request, "search")
    return discover_service.search_podcasts(yt, q, limit)

@app.get("/api/podcasts/show/{browse_id}")
def api_podcast_show(browse_id: str):
    if not re.match(r"^[A-Za-z0-9_-]{4,80}$", browse_id or ""):
        raise HTTPException(400, "browse_id inválido")
    detail = discover_service.get_podcast_detail(yt, browse_id)
    if not detail:
        raise HTTPException(404, "Podcast não encontrado")
    return detail

@app.get("/api/podcasts/subs")
def api_podcast_subs(request: Request):
    u = _current_user(request)
    with db() as con:
        rows = con.execute(
            "SELECT browse_id, title, author, thumbnail, added_at FROM podcast_subs WHERE user_id=? ORDER BY added_at DESC",
            (u["id"],),
        ).fetchall()
    return [dict(r) for r in rows]

@app.post("/api/podcasts/subs")
def api_podcast_sub_add(body: dict, request: Request):
    u = _current_user(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "Corpo inválido")
    bid = str(body.get("browseId") or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{4,80}$", bid):
        raise HTTPException(400, "browseId inválido")
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO podcast_subs (user_id, browse_id, title, author, thumbnail, added_at) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)",
            (u["id"], bid, str(body.get("title") or "")[:200], str(body.get("author") or "")[:200], str(body.get("thumbnail") or "")[:500]),
        )
    return {"ok": True}

@app.delete("/api/podcasts/subs/{browse_id}")
def api_podcast_sub_del(browse_id: str, request: Request):
    u = _current_user(request)
    with db() as con:
        con.execute("DELETE FROM podcast_subs WHERE user_id=? AND browse_id=?", (u["id"], browse_id))
    return {"ok": True}

@app.get("/api/podcasts/progress")
def api_podcast_progress_list(request: Request):
    u = _current_user(request)
    with db() as con:
        rows = con.execute(
            "SELECT video_id, title, artist, thumbnail, position, duration, completed, updated_at FROM podcast_progress WHERE user_id=? ORDER BY updated_at DESC LIMIT 50",
            (u["id"],),
        ).fetchall()
    return [
        {
            "videoId": r["video_id"],
            "title": r["title"] or "",
            "artist": r["artist"] or "",
            "thumbnail": r["thumbnail"] or "",
            "position": float(r["position"] or 0),
            "duration": float(r["duration"] or 0),
            "completed": bool(r["completed"]),
            "updatedAt": r["updated_at"],
            "isPodcast": True,
        }
        for r in rows
    ]

@app.post("/api/podcasts/progress/{video_id}")
def api_podcast_progress_save(video_id: str, body: dict, request: Request):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "Corpo inválido")
    try:
        pos = max(0.0, float(body.get("position") or 0))
        dur = max(0.0, float(body.get("duration") or 0))
    except Exception:
        raise HTTPException(400, "Valores inválidos")
    comp = 1 if (body.get("completed") or (dur > 30 and pos >= dur - 15)) else 0
    with db() as con:
        con.execute(
            """INSERT OR REPLACE INTO podcast_progress
               (user_id, video_id, title, artist, thumbnail, position, duration, completed, updated_at)
               VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
            (
                u["id"], video_id,
                str(body.get("title") or "")[:200],
                str(body.get("artist") or "")[:200],
                str(body.get("thumbnail") or "")[:500],
                pos, dur, comp,
            ),
        )
    return {"ok": True, "completed": bool(comp)}

@app.get("/api/radios/search")
def api_radios_search(request: Request, q: str = "", country: str = "BR", tag: str = "", limit: int = Query(30, ge=1, le=60)):
    _check_rate_limit(request, "search")
    res = discover_service.search_live_radios(q, country, tag, limit)
    try:
        _radio_remember(r.get("streamUrl") for r in (res or []) if isinstance(r, dict))
    except Exception:
        pass
    return res

@app.get("/api/radios/favs")
def api_radios_favs(request: Request):
    u = _current_user(request)
    with db() as con:
        rows = con.execute(
            "SELECT stationuuid, name, country, tags, favicon, stream_url, bitrate FROM live_radio_favs WHERE user_id=? ORDER BY added_at DESC",
            (u["id"],),
        ).fetchall()
    return [
        {
            "stationuuid": r["stationuuid"],
            "name": r["name"] or "Rádio",
            "country": r["country"] or "",
            "tags": r["tags"] or "",
            "favicon": r["favicon"] or "",
            "streamUrl": r["stream_url"],
            "bitrate": int(r["bitrate"] or 0),
            "isLiveRadio": True,
        }
        for r in rows
    ]

@app.post("/api/radios/favs")
def api_radios_fav_add(body: dict, request: Request):
    u = _current_user(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "Corpo inválido")
    suid = str(body.get("stationuuid") or "").strip()[:64]
    surl = str(body.get("streamUrl") or "").strip()
    if not suid or not _is_safe_url(surl):
        raise HTTPException(400, "Estação ou URL inválida")
    with db() as con:
        con.execute(
            """INSERT OR REPLACE INTO live_radio_favs
               (user_id, stationuuid, name, country, tags, favicon, stream_url, bitrate, added_at)
               VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
            (
                u["id"], suid,
                str(body.get("name") or "Rádio")[:200],
                str(body.get("country") or "")[:32],
                str(body.get("tags") or "")[:120],
                str(body.get("favicon") or "")[:500],
                surl[:1000],
                int(body.get("bitrate") or 0),
            ),
        )
    return {"ok": True}

@app.delete("/api/radios/favs/{stationuuid}")
def api_radios_fav_del(stationuuid: str, request: Request):
    u = _current_user(request)
    with db() as con:
        con.execute("DELETE FROM live_radio_favs WHERE user_id=? AND stationuuid=?", (u["id"], stationuuid))
    return {"ok": True}

# URLs de rádio que o PRÓPRIO servidor entregou (busca recente) ou que estão salvas como favoritas.
# O proxy só abre essas — antes aceitava qualquer URL pública (proxy aberto para convidados).
_radio_known: dict[str, float] = {}
_radio_known_lock = threading.Lock()
_RADIO_KNOWN_TTL = 6 * 3600.0
_RADIO_KNOWN_MAX = 5000

def _radio_remember(urls) -> None:
    now = time.time()
    with _radio_known_lock:
        if len(_radio_known) > _RADIO_KNOWN_MAX:
            for k in [k for k, t in _radio_known.items() if now - t > _RADIO_KNOWN_TTL]:
                _radio_known.pop(k, None)
            for k in sorted(_radio_known, key=_radio_known.get)[:max(0, len(_radio_known) - _RADIO_KNOWN_MAX // 2)]:
                _radio_known.pop(k, None)
        for u in urls:
            if u:
                _radio_known[str(u).strip()] = now

def _radio_url_known(url: str) -> bool:
    with _radio_known_lock:
        ts = _radio_known.get(url)
    if ts is not None and time.time() - ts <= _RADIO_KNOWN_TTL:
        return True
    try:
        with db() as con:
            return con.execute("SELECT 1 FROM live_radio_favs WHERE stream_url=? LIMIT 1", (url,)).fetchone() is not None
    except Exception:
        return False

class _GateToken:
    """Devolve a vaga do semáforo UMA vez, venha o aviso do gerador ou do background."""
    def __init__(self, sem):
        self._sem, self._done, self._lock = sem, False, threading.Lock()
    def release(self):
        with self._lock:
            if self._done:
                return
            self._done = True
        self._sem.release()

@app.get("/api/radios/stream")
def api_radios_stream(request: Request, url: str = Query(..., min_length=8, max_length=1000)):
    """Proxy SSRF-safe para estações de rádio ao vivo (resolve mixed-content HTTPS e CORS).
    Só abre URLs conhecidas (busca/favoritas), com rate limit e teto de streams simultâneos."""
    _check_rate_limit(request, "radio")
    cur = url.strip()
    if not _is_safe_url(cur):
        raise HTTPException(400, "URL de rádio bloqueada por segurança")
    if not _radio_url_known(cur):
        raise HTTPException(403, "Estação não reconhecida: busque a rádio de novo ou salve-a nas favoritas.")
    if not _radio_gate.acquire(blocking=False):
        raise HTTPException(503, "Muitas rádios abertas agora. Tente de novo em instantes.",
                            headers={"Retry-After": "5"})
    token = _GateToken(_radio_gate)
    try:
        return _open_radio_stream(cur, token)
    except BaseException:
        token.release()
        raise

def _open_radio_stream(cur: str, token: "_GateToken"):
    resp = None
    for _ in range(5):
        if not _is_safe_url(cur):
            raise HTTPException(400, "URL de rádio bloqueada por segurança")
        try:
            r = _safe_get(cur, headers={"User-Agent": UA, "Icy-MetaData": "0"}, stream=True, timeout=(6, 15))
        except Exception as e:
            raise HTTPException(502, "Rádio indisponível no momento.")
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location")
            r.close()
            if not loc:
                raise HTTPException(502, "Redirecionamento inválido")
            cur = urllib.parse.urljoin(cur, loc)
            continue
        if not r.ok:
            st_c = r.status_code
            r.close()
            raise HTTPException(502, f"Estação retornou HTTP {st_c}")
        resp = r
        break
    if resp is None:
        raise HTTPException(502, "Muitos redirecionamentos na estação")

    ctype = (resp.headers.get("content-type") or "audio/mpeg").split(";")[0].strip()
    if not (ctype.startswith("audio/") or ctype in ("application/ogg", "application/octet-stream", "application/vnd.apple.mpegurl")):
        ctype = "audio/mpeg"

    def _iter_radio():
        try:
            for chunk in resp.iter_content(chunk_size=16 * 1024):
                if chunk:
                    yield chunk
        finally:
            try:
                resp.close()
            except Exception:
                pass
            token.release()

    from starlette.background import BackgroundTask
    return StreamingResponse(_iter_radio(), media_type=ctype, headers={"Cache-Control": "no-store"},
                             background=BackgroundTask(token.release))

# ---------- Letras multi-fonte (LRCLIB sincronizada + YouTube Music) ----------
from lyrics_service import (
    LyricsResolver,
    clean_title_for_lyrics as _clean_title_for_lyrics,
    lrclib_fetch as _lrclib_fetch,
)

_lyr_anon = None
_lyr_anon_lock = threading.Lock()

def _anon_lazy():
    global _lyr_anon
    with _lyr_anon_lock:
        if _lyr_anon is None:
            _lyr_anon = _new_yt()
        return _lyr_anon

_lyrics_resolver = LyricsResolver(lambda: (yt, _anon_lazy))

@app.get("/api/lyrics/{video_id}")
def lyrics(video_id: str, title: str = "", artist: str = "", duration: float = 0):
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    if not title:
        m = _cache_lookup(video_id)
        if m:
            title, artist = m.get("title") or "", m.get("artist") or ""
    res, from_cache = _lyrics_resolver.resolve(video_id, title, artist, duration or None)
    if res is None:
        raise HTTPException(404, "Sem letras disponíveis para esta faixa.")
    return {**res, "cached": from_cache}

@app.get("/", response_class=HTMLResponse)
def index():
    for candidate in [BASE / "static" / "index.html", BASE / "index.html"]:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise HTTPException(500, "index.html não encontrado.")

@app.get("/api/search")
def search(request: Request, q: str = Query(..., min_length=1), limit: int = Query(SEARCH_LIMIT, ge=1, le=SEARCH_LIMIT)):
    _check_rate_limit(request, "search")
    results = search_songs(q, limit)
    if results:
        # pré-aquece as 3 primeiras: clicar em qualquer uma delas toca quase na hora
        prewarm([r["videoId"] for r in results[:3]])
    return results

# ---------- Página do artista ----------
# O "artista" aqui é o canal do YouTube: puxa os uploads do canal via yt-dlp
# (modo flat, barato) e ordena por views — as mais tocadas primeiro. Sem canal
# conhecido, cai num ytsearch pelo nome.
ARTIST_LIMIT = 30
ARTIST_TTL = 1800
_artist_cache: dict[str, tuple[float, dict]] = {}
_artist_lock = threading.Lock()

def _flat_track(e) -> dict | None:
    vid = (e or {}).get("id")
    if not vid or not VID_RE.match(vid):
        return None
    dur = e.get("duration")
    dur_s = f"{int(dur // 60)}:{int(dur % 60):02d}" if isinstance(dur, (int, float)) and dur else ""
    return {"videoId": vid, "title": e.get("title") or "Sem título",
            "artist": e.get("uploader") or e.get("channel") or "YouTube",
            "channelId": e.get("channel_id") or "",
            "thumbnail": f"/api/thumb/{vid}", "duration": dur_s}

@app.get("/api/artist")
def artist_tracks(request: Request, id: str = "", name: str = ""):
    _check_rate_limit(request, "search")
    name = (name or "").strip()
    aid = (id or "").strip()
    if aid and not aid.startswith("UC"):
        aid = ""   # browseId do YT Music não vira URL de canal
    if not aid and not name:
        raise HTTPException(400, "informe o id ou o nome do artista")
    key = aid or ("n:" + name.lower())
    with _artist_lock:
        hit = _artist_cache.get(key)
        if hit and time.time() - hit[0] < ARTIST_TTL:
            return {**hit[1], "cached": True}
    if aid:
        disp_name = name or aid
    else:
        disp_name = name
    def _fetch(url: str, pl_end: int):
        opts = _base_ydl_opts()
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = pl_end
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    info = None
    if aid:
        try:
            info = _search_pool.submit(_fetch, f"https://www.youtube.com/channel/{aid}/videos", 60).result(timeout=60)
        except Exception:
            info = None   # canal de artista do YT Music não tem aba "Videos" — cai na busca
    if not info or not (info.get("entries") or []):
        if not name:
            raise HTTPException(502, "não consegui puxar as músicas deste canal e não sei o nome do artista")
        try:
            info = _search_pool.submit(_fetch, f"ytsearch{ARTIST_LIMIT}:{name}", ARTIST_LIMIT).result(timeout=60)
        except Exception as e:
            raise HTTPException(502, _friendly_error(e, admin=_is_admin_req(request)))
    seen, tracks = set(), []
    for e in (info or {}).get("entries") or []:
        t = _flat_track(e)
        if not t or t["videoId"] in seen:
            continue
        seen.add(t["videoId"])
        tracks.append(t)
    if aid:
        # canal: uploads vêm por data — guarda as views do entry e reordena
        # pelas mais tocadas (as principais do artista primeiro)
        views = {e.get("id"): (e.get("view_count") or 0) for e in (info or {}).get("entries") or []}
        tracks.sort(key=lambda t: views.get(t["videoId"] or "", 0), reverse=True)
    tracks = tracks[:ARTIST_LIMIT]
    payload = {"name": disp_name, "channelId": aid, "tracks": tracks}
    with _artist_lock:
        _artist_cache[key] = (time.time(), payload)
        if len(_artist_cache) > 50:
            for k_old, _ in sorted(_artist_cache.items(), key=lambda kv: kv[1][0])[:25]:
                _artist_cache.pop(k_old, None)
    return payload

@app.get("/api/resolve/{video_id}")
def resolve(video_id: str, request: Request, title: str = "", artist: str = ""):
    _check_rate_limit(request, "resolve")     # balde próprio: o pré-aquecimento por hover não gasta o do play
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    with _wanted_lock:
        playing_now = bool(_wanted) and video_id not in _wanted
    if playing_now or not _resolve_gate.acquire(blocking=False):
        # Alguém está esperando uma música agora: não disputa com ela. Fica na fila
        # sequencial de pré-cache, que roda quando o servidor desocupar.
        _enqueue_warm([video_id])
        return {"url": None, "cached": False}
    try:
        data = get_stream_data(video_id)
    except Exception as e:
        # Pré-aquecimento da próxima faixa: falhar aqui NÃO é erro do usuário —
        # devolve 200 com url nula em vez de 502 (log limpo; o play real, no
        # /api/stream, resolve na hora porque lá urgent=True ignora cooldown).
        print(f"ℹ️ pré-aquecimento de {video_id} adiado: {_redact(str(e))[:120]}")
        return {"url": None, "cached": False}
    finally:
        _resolve_gate.release()
    hit = _cache_lookup(video_id)
    if SETTINGS.get("cache_enabled") and SETTINGS.get("prefetch_next", True):
        if hit:
            # já está em cache: só anexa título/artista se o meta ainda não tem
            if (title or artist) and not (hit.get("title") or hit.get("artist")):
                hit["title"], hit["artist"], hit["at"] = title, artist, time.time()
                try:
                    _cache_write_meta(video_id, hit)
                except Exception:
                    pass
        else:
            threading.Thread(target=_prefetch_audio, args=(video_id, title, artist),
                             daemon=True).start()
    return {"url": data["url"], "cached": hit is not None}

def _wanted_scope(fn):
    """Marca o vídeo como 'pedido ativo' durante a requisição de stream.
    Multi-aparelho: cada request protege o seu próprio vídeo; a extração
    urgent só é cancelada quando NINGUÉM está mais pedindo aquele vídeo."""
    def wrapper(video_id: str, request: Request):
        _want(video_id)
        try:
            return fn(video_id, request)
        finally:
            _unwant(video_id)
    return wrapper

@app.get("/api/stream/{video_id}")
@_wanted_scope
def stream(video_id: str, request: Request):
    _check_rate_limit(request, "stream")
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    rng = request.headers.get("range")
    retry = bool(request.query_params.get("r"))   # retry do frontend: ignora cooldown
    # Cache inteligente: anota a transição "o que costuma ouvir depois desta" (o play
    # em si é contado só nas saídas bem-sucedidas, pra retry de erro não inflar)
    first_try = not retry
    u = _current_user(request)
    uid = int(u["id"]) if u.get("id") is not None else 1
    if first_try:
        now = time.time()
        with _last_stream_lock:
            prev_entry = _user_last_stream.get(uid)
            _user_last_stream[uid] = (video_id, now)
        if prev_entry:
            prev_id, prev_ts = prev_entry
            diff = now - prev_ts
            # Skip-guard: só grava se a faixa anterior tocou por pelo menos 10s e não mais de 20 min (1200s)
            if 10 <= diff <= 1200 and prev_id != video_id and VID_RE.match(prev_id):
                _bump_next(prev_id, video_id, user_id=uid)
    # 1) música JÁ BAIXADA? toca direto do disco — zero YouTube, zero cache (Koel-style)
    if not retry:
        dl = _serve_from_download(video_id, rng)
        if dl is not None:
            print(f"📥 {video_id} servido do download local (sem tocar no YouTube)")
            if first_try:
                _count_play(video_id)
            _session_serve("cache", int(dl.headers.get("Content-Length") or 0))
            return dl
    # 2) cache local: arquivo completo em disco → resposta instantânea, sem depender do YouTube
    if not retry:
        cached = _serve_from_cache(video_id, rng)
        if cached is not None:
            print(f"💾 {video_id} servido do cache local")
            if first_try:
                _count_play(video_id)
            _session_serve("cache", int(cached.headers.get("Content-Length") or 0))
            return cached
    tried = []
    tried_set = set()
    def _note_fail(d, st):
        # marca o client como ruim pra este vídeo + tira a URL podre do cache
        c = (d or {}).get("client", "")
        if c:
            tried_set.add(c)
            if c not in tried:
                tried.append(c)
        _mark_bad_client(video_id, c)
        if st in (403, 410, 429) and c:
            _client_mark_fail(c)
            with _health_lock:
                _CLIENT_MS.pop(c, None)
                if _last_ok.get("label") == c:
                    _last_ok["label"] = None
        with _cache_lock:
            cur = _stream_cache.get(video_id)
            if cur is not None and cur[1] is d:
                _stream_cache.pop(video_id, None)

    def _try_alts(u, d, max_alts=2):
        for alt in list((d.get("alts") or []))[:max_alts]:
            if u.status_code < 400:
                break
            st = u.status_code
            u.close()
            print(f"⚠️ HTTP {st} em {video_id} (client {d.get('client')}); tentando formato alternativo do mesmo client...")
            u, d = open_upstream(video_id, rng, data=d, alt_url=alt)
        return u, d

    # Teto de extrações simultâneas: cada uma segura 1 das 40 threads do pool padrão por até
    # ~60s; sem teto, poucas pessoas trocando de faixa congelavam favoritos/histórico/playlists.
    _gate = _acquire_extract_gate()
    try:
        try:
            # No retry (?r= do frontend) evita DE CARA os clients que acabaram de
            # devolver 403 neste vídeo: sem isso o retry repetia o MESMO client
            # queimado (extração inteira de novo + 403 de novo = ~17s perdidos).
            upstream, data = open_upstream(video_id, rng, ignore_cooldown=retry, urgent=True,
                                           avoid=_bad_clients_for(video_id) if retry else ())

            # Escada de contorno pós-403:
            # 1) formato ALTERNATIVO da MESMA extração — o SABR às vezes trava só um itag
            upstream, data = _try_alts(upstream, data, max_alts=2)

            # 2) troca de client percorrendo TODOS os clients disponíveis (não só 1 troca)
            max_swaps = max(1, len(_clients_full()))
            for _ in range(max_swaps):
                if upstream.status_code < 400:
                    break
                st = upstream.status_code
                upstream.close()
                _note_fail(data, st)
                avoid_now = tried_set | _bad_clients_for(video_id)
                if len(avoid_now) >= len(_clients_full()):
                    break
                print(f"⚠️ HTTP {st} no stream de {video_id} (client {data.get('client')}), trocando de client...")
                upstream, data = open_upstream(video_id, rng, force=True,
                                               avoid=avoid_now, urgent=True)
                upstream, data = _try_alts(upstream, data, max_alts=1)

            # 3) última cartada no servidor: o 403 do googlevideo costuma ser transitório —
            #    pausa curta e extração novinha sem evitar ninguém
            if upstream.status_code >= 400:
                st = upstream.status_code
                upstream.close()
                _note_fail(data, st)
                print(f"⚠️ HTTP {st} de novo em {video_id} (client {data.get('client')}); pausa de 2s e última tentativa...")
                time.sleep(2.0)
                upstream, data = open_upstream(video_id, rng, force=True,
                                               ignore_cooldown=True, urgent=True)
        except Exception as e:
            raise HTTPException(502, _friendly_error(e, admin=_is_admin_req(request)))
    finally:
        _gate.release()

    if upstream.status_code >= 400:
        st = upstream.status_code
        url = (data or {}).get("url") or ""
        upstream.close()
        _note_fail(data, st)
        # 4) último recurso: devolve 302 e deixa o NAVEGADOR buscar direto no
        #    googlevideo — a impressão digital TLS/headers do navegador às vezes
        #    passa onde o requests do Python leva 403. Pior cenário: o <audio>
        #    dispara 'error' e o app pula pra próxima faixa (nunca fica mudo).
        if st in (403, 429) and "googlevideo.com" in url:
            print(f"↪️ {video_id}: 302 direto ao googlevideo como último recurso (navegador tenta)")
            if first_try:
                _count_play(video_id)
                _smart_warm_after(video_id, user_id=uid)
            return RedirectResponse(url, status_code=302)
        tried_txt = ', '.join(tried) or (data or {}).get('client')
        print(f"⚠️ {video_id}: upstream HTTP {st} (clients tentados: {tried_txt})")
        if _is_admin_req(request):
            extra = ("\n\n💡 O YouTube recusou o áudio nos clients disponíveis.\n"
                     "    Se persistir: USE_COOKIES=1 com um cookies.txt do navegador,"
                     " ou rode `pip install -U yt-dlp`.") if st in (403, 410) else ""
            raise HTTPException(502, f"Upstream HTTP {st} (clients tentados: {tried_txt}).{extra}")
        raise HTTPException(502, "O YouTube recusou este áudio agora. Tente de novo em instantes.")

    _record_cdn_ok((data or {}).get("client", ""))

    passthrough = {}
    for h in ("Content-Type", "Content-Range", "Accept-Ranges"):
        v = upstream.headers.get(h)
        if v:
            passthrough[h] = v
    # Content-Length só faz sentido se a resposta não vier comprimida
    # (o requests descomprime transparentemente, o que desalinha o tamanho)
    if not upstream.headers.get("Content-Encoding"):
        cl = upstream.headers.get("Content-Length")
        if cl:
            passthrough["Content-Length"] = cl
    passthrough.setdefault("Content-Type", "audio/mp4")
    passthrough.setdefault("Accept-Ranges", "bytes")

    plan = _cache_plan(upstream, rng)   # resposta integral? guarda no cache em paralelo
    if plan:
        expected, ct = plan
        tmp = CACHE_DIR / f"{video_id}.{uuid.uuid4().hex[:8]}.part"

        def iterate():
            n = 0
            try:
                with open(tmp, "wb") as f:
                    for chunk in upstream.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            f.write(chunk)
                            n += len(chunk)
                            yield chunk
            finally:
                upstream.close()
                if n == expected and _cache_promote(video_id, tmp, n, ct,
                                                    client=data.get("client", "")):
                    print(f"💾 {video_id} guardado no cache ({n / 1048576:.1f} MB)")
                else:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
    else:
        def iterate():
            try:
                for chunk in upstream.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()

    if first_try:
        _count_play(video_id)
    _session_serve("net", int(passthrough.get("Content-Length") or 0))
    if first_try:
        _smart_warm_after(video_id, user_id=uid)
    return StreamingResponse(iterate(), status_code=upstream.status_code, headers=passthrough)

# ---------- Configurações (painel Config) ----------
@app.get("/api/settings")
def get_settings(request: Request):
    u = _current_user(request)
    if not u.get("is_admin"):
        return {"settings": {"learn_next": bool(SETTINGS.get("learn_next", True))}}
    pub_settings = dict(SETTINGS)
    pub_settings.pop("pair_key", None)
    return {
        "settings": pub_settings,
        "cache_dir": str(CACHE_DIR),
        "ytdlp_version": getattr(yt_dlp.version, "__version__", "?"),
    }

def _apply_settings(data: dict) -> list:
    errs = []
    def as_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "sim")
        return None
    def as_int(v):
        try:
            return int(v)
        except Exception:
            return None
    for key in ("cache_enabled", "prefetch_next", "force_ipv4", "use_cookies",
                "smart_cache", "learn_next", "cloudflare_tunnel", "hifi_enabled"):   # (fix glm: o zcode tinha deixado os
        # interruptores do cache inteligente SEM caminho de escrita — a UI mudava
        # e o app ignorava, porque _cache_evict/learn_next lêm mas ninguém gravava)
        if key in data:
            b = as_bool(data[key])
            if b is None:
                errs.append(f"{key} não é booleano")
            else:
                SETTINGS[key] = b
    if "cache_limit_mb" in data:
        n = as_int(data["cache_limit_mb"])
        if n is None:
            errs.append("cache_limit_mb não é número")
        else:
            SETTINGS["cache_limit_mb"] = max(50, min(10240, n))
    if "race_wave" in data:
        n = as_int(data["race_wave"])
        if n is None:
            errs.append("race_wave não é número")
        else:
            SETTINGS["race_wave"] = max(1, min(4, n))
    if "extract_timeout" in data:
        n = as_int(data["extract_timeout"])
        if n is None:
            errs.append("extract_timeout não é número")
        else:
            SETTINGS["extract_timeout"] = max(10, min(60, n))
    if "mp3_quality" in data:
        q = str(data["mp3_quality"]).strip()
        if q not in ("128", "192", "320"):
            errs.append("mp3_quality deve ser 128, 192 ou 320")
        else:
            SETTINGS["mp3_quality"] = q
    if "hifi_api_url" in data:
        raw_u = str(data["hifi_api_url"] or "").strip().rstrip("/")
        if raw_u and not re.match(r"^https?://[^\s]{3,490}$", raw_u, re.IGNORECASE):
            errs.append("hifi_api_url deve começar com http:// ou https://")
        else:
            SETTINGS["hifi_api_url"] = raw_u
    if "hifi_quality" in data:
        hq = str(data["hifi_quality"] or "").strip().upper()
        if hq not in ("LOSSLESS", "HI_RES_LOSSLESS"):
            errs.append("hifi_quality deve ser LOSSLESS ou HI_RES_LOSSLESS")
        else:
            SETTINGS["hifi_quality"] = hq
    _save_settings()
    _cache_evict()   # se o limite caiu, os mais antigos saem agora
    return errs

@app.post("/api/settings")
def update_settings(data: dict, request: Request):
    _require_admin(request)
    if not isinstance(data, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    errs = _apply_settings(data)
    if errs:
        raise HTTPException(400, "Valores inválidos: " + "; ".join(errs))
    pub_settings = dict(SETTINGS)
    pub_settings.pop("pair_key", None)
    return {"ok": True, "settings": pub_settings}

# ---------- Hi-Fi / Tidal FLAC (upgrade em segundo plano com fallback YouTube) ----------
_hifi_inflight_lock = threading.Lock()
_hifi_inflight: set[str] = set()

@app.post("/api/hifi/test")
def hifi_test_connection(data: dict, request: Request):
    _require_admin(request)
    import hifi_service
    api_url = str((data or {}).get("hifi_api_url") or SETTINGS.get("hifi_api_url") or "").strip().rstrip("/")
    if not api_url or not re.match(r"^https?://[^\s]{3,490}$", api_url, re.IGNORECASE):
        raise HTTPException(400, "Informe uma URL http:// ou https:// válida")
    tr = hifi_service.search_tidal_track(api_url, "Bohemian Rhapsody", "Queen", timeout=6.0)
    if not tr:
        return {"ok": False, "detail": "API não respondeu ou não retornou faixas"}
    return {"ok": True, "sample": tr}

@app.post("/api/hifi/upgrade/{video_id}")
def hifi_upgrade_track(video_id: str, request: Request, data: dict | None = None):
    _current_user(request)
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    if not SETTINGS.get("hifi_enabled"):
        return {"ok": False, "fallback": "youtube", "reason": "Modo Hi-Fi desativado"}
    api_url = str(SETTINGS.get("hifi_api_url") or "").strip().rstrip("/")
    if not api_url:
        return {"ok": False, "fallback": "youtube", "reason": "URL da API Hi-Fi não configurada"}

    existing = _cache_lookup(video_id)
    if existing and existing.get("client") == "tidal-hifi":
        return {
            "ok": True,
            "upgraded": True,
            "already_hifi": True,
            "source": "tidal-hifi",
            "content_type": existing.get("content_type") or "audio/flac",
            "size_bytes": int(existing.get("size") or 0),
        }

    with _hifi_inflight_lock:
        if video_id in _hifi_inflight:
            return {"ok": False, "fallback": "youtube", "reason": "upgrade já em andamento"}
        _hifi_inflight.add(video_id)

    tmp = CACHE_DIR / f"{video_id}.hifi.{uuid.uuid4().hex[:8]}.part"
    try:
        import hifi_service
        body = data if isinstance(data, dict) else {}
        title = str(body.get("title") or request.query_params.get("title") or "").strip()
        artist = str(body.get("artist") or request.query_params.get("artist") or "").strip()
        if not title and existing:
            title = str(existing.get("title") or "")
            artist = str(existing.get("artist") or "")
        if not title:
            return {"ok": False, "fallback": "youtube", "reason": "título ausente para busca Hi-Fi"}

        tr = hifi_service.search_tidal_track(api_url, title, artist, timeout=8.0)
        if not tr:
            return {"ok": False, "fallback": "youtube", "reason": "faixa não encontrada no Tidal"}

        quality = str(SETTINGS.get("hifi_quality") or "LOSSLESS").upper()
        manifest = hifi_service.fetch_tidal_manifest(api_url, tr["id"], quality=quality, timeout=10.0)
        if not manifest:
            return {"ok": False, "fallback": "youtube", "reason": "manifesto DASH/FLAC indisponível"}

        ok, ct_or_err = hifi_service.download_hifi_to_file(manifest, tmp, timeout=60.0)
        if not ok or not tmp.is_file():
            return {"ok": False, "fallback": "youtube", "reason": ct_or_err}

        size = tmp.stat().st_size
        # Sucesso no Tidal: remove o cache antigo do YouTube e promove o FLAC do Tidal
        _cache_delete(video_id)
        if not _cache_promote(
            video_id,
            tmp,
            size,
            ct_or_err,
            title=tr.get("title") or title,
            artist=tr.get("artist") or artist,
            client="tidal-hifi",
        ):
            return {"ok": False, "fallback": "youtube", "reason": "falha ao promover cache FLAC"}

        print(f"💿 Hi-Fi FLAC: {video_id} substituído pelo Tidal ({round(size / 1048576, 1)} MB)")
        return {
            "ok": True,
            "upgraded": True,
            "already_hifi": False,
            "source": "tidal-hifi",
            "content_type": ct_or_err,
            "size_bytes": size,
            "tidal_title": tr.get("title") or title,
            "tidal_artist": tr.get("artist") or artist,
        }
    finally:
        with _hifi_inflight_lock:
            _hifi_inflight.discard(video_id)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

# ---------- Cache local (painel Config) ----------
@app.get("/api/cache/stats")
def cache_stats(request: Request):
    _require_admin(request)
    items, used = [], 0
    if _use_cache_db():
        with db() as con:
            rows = con.execute(
                "SELECT video_id, title, artist, size, at FROM cache_entries ORDER BY at DESC"
            ).fetchall()
        if not rows and any(CACHE_DIR.glob("*.meta.json")):
            _cache_sync_db()
            with db() as con:
                rows = con.execute(
                    "SELECT video_id, title, artist, size, at FROM cache_entries ORDER BY at DESC"
                ).fetchall()
        stale = []
        for r in rows:
            vid = r["video_id"]
            audio, _ = _cache_paths(vid)
            if not audio.is_file():
                stale.append(vid)
                continue
            size = int(r["size"] or 0) or audio.stat().st_size
            used += size
            at_val = float(r["at"] or 0)
            items.append({
                "video_id": vid,
                "title": r["title"] or "",
                "artist": r["artist"] or "",
                "size_bytes": size,
                "size_mb": round(size / 1048576, 1),
                "at": datetime.datetime.fromtimestamp(at_val).isoformat(timespec="seconds") if at_val else "",
            })
        if stale:
            try:
                with db() as con:
                    con.executemany("DELETE FROM cache_entries WHERE video_id=?", [(v,) for v in stale])
            except Exception:
                pass
    else:
        for meta_p in CACHE_DIR.glob("*.meta.json"):
            vid = meta_p.name[:-len(".meta.json")]
            audio, _ = _cache_paths(vid)
            if not audio.is_file():
                continue
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                size = audio.stat().st_size
                used += size
                items.append({
                    "video_id": vid,
                    "title": m.get("title") or "",
                    "artist": m.get("artist") or "",
                    "size_bytes": size,
                    "size_mb": round(size / 1048576, 1),
                    "at": (datetime.datetime.fromtimestamp(float(m["at"])).isoformat(timespec="seconds")
                           if m.get("at") else ""),
                })
            except Exception:
                continue
        items.sort(key=lambda x: x["at"], reverse=True)
    # estatísticas de sessão + inteligentes (restauradas — o zcode tinha
    # reconstruído este endpoint sem elas: os dados eram coletados por
    # _session_serve() no stream mas nunca mais expostos pra UI)
    with _stats_lock:
        _sess = dict(_session_stats)
    _tot = _sess.get("cache", 0) + _sess.get("net", 0)
    _hit = round(100 * _sess.get("cache", 0) / _tot, 1) if _tot else 0.0
    try:
        with db() as con:
            _top = [dict(r) for r in con.execute(
                "SELECT video_id, n FROM plays ORDER BY n DESC, last_at DESC LIMIT 8")]
    except Exception:
        _top = []
    return {
        "enabled": bool(SETTINGS.get("cache_enabled")),
        "limit_mb": int(SETTINGS.get("cache_limit_mb") or 512),
        "used_mb": round(used / 1048576, 1),
        "used_bytes": used,
        "count": len(items),
        "items": items[:100],
        "served_cache": _sess.get("cache", 0),
        "served_net": _sess.get("net", 0),
        "saved_mb": round(_sess.get("bytes", 0) / 1048576, 1),
        "hit_rate": _hit,
        "top": _top,
        "smart": bool(SETTINGS.get("smart_cache", True)),
        "learn": bool(SETTINGS.get("learn_next", True)),
    }

def _cache_delete(vid: str) -> bool:
    audio, meta_p = _cache_paths(vid)
    ok = False
    for p in (audio, meta_p):
        if p.is_file():
            try:
                p.unlink()
                ok = True
            except Exception:
                pass
    with _cache_touch_lock:
        _cache_touch_mem.pop(vid, None)
    _cache_db_delete(vid)
    return ok

@app.delete("/api/cache")
def cache_clear(request: Request):
    _require_admin(request)
    n = 0
    with _disk_lock:   # não apagar pela metade enquanto um stream promove o cache
        for p in list(CACHE_DIR.glob("*.meta.json")) + list(CACHE_DIR.glob("*.audio")):
            try:
                if p.is_file():
                    p.unlink()
                    if p.name.endswith(".meta.json"):
                        n += 1
            except Exception:
                pass
        for part in CACHE_DIR.glob("*.part"):
            try:
                part.unlink()
                n += 1
            except Exception:
                pass
    with _cache_touch_lock:
        _cache_touch_mem.clear()
    if _use_cache_db():
        try:
            with db() as con:
                con.execute("DELETE FROM cache_entries")
        except Exception:
            pass
    return {"ok": True, "removed": n}

@app.delete("/api/cache/{video_id}")
def cache_delete_one(video_id: str, request: Request):
    _require_admin(request)
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    return {"ok": _cache_delete(video_id)}

@app.post("/api/cache/warm")
def cache_warm(body: dict):
    """Enfileira faixas para pré-cache EM ORDEM (uma por vez) — leitura sequencial.
    O worker pula o que já está no cache; respeita cache_enabled + prefetch_next."""
    if not SETTINGS.get("cache_enabled") or not SETTINGS.get("prefetch_next", True):
        return {"ok": True, "queued": 0, "reason": "prefetch desligado no painel"}
    if not isinstance(body, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    ids = body.get("ids")
    if not isinstance(ids, list):
        raise HTTPException(400, "corpo deve ser {\"ids\": [...]}")
    _ensure_warm_worker()
    n = 0
    with _warm_cond:
        for v in ids[:50]:
            v = str(v or "")
            if VID_RE.match(v) and v not in _warm_set:
                _warm_set.add(v)
                _warm_q.append(v)
                n += 1
        if n:
            _warm_cond.notify_all()
    return {"ok": True, "queued": n}

# ---------- Saúde do servidor ----------
_BOOT_TS = time.time()

@app.get("/api/health")
def api_health(request: Request):
    """Qualquer cliente: só 'está vivo'. Admin: ocupação dos limites e da faixa rápida."""
    base = {"ok": True, "uptime_s": int(time.time() - _BOOT_TS)}
    if not _is_admin_req(request):
        return base
    with _direct_lock:
        dh = list(_direct_hist)
    with _ws_ip_lock:
        ws_conns = sum(_ws_ip_conns.values())
    base.update({
        "extracoes_em_andamento": _EXTRACT_MAX - _extract_gate._value,
        "extracoes_max": _EXTRACT_MAX,
        "preaquecimentos_em_andamento": _resolve_gate._initial_value - _resolve_gate._value,
        "radios_abertas": _radio_gate._initial_value - _radio_gate._value,
        "ws_conexoes": ws_conns,
        "ws_salas": len(_ws_hub.together),
        "cache_urls": len(_stream_cache),
        "faixa_rapida": {"ativa": DIRECT_INNERTUBE, "amostras": len(dh),
                         "taxa_acerto": round(sum(dh) / len(dh), 2) if dh else None},
        "ytdlp": getattr(yt_dlp.version, "__version__", None),
    })
    return base

# ---------- Saúde do motor de extração (apontamento do Argon) ----------
# O _client_health só aparecia no terminal; agora o painel VÊ e PODE resetar.
@app.get("/api/clients/health")
def clients_health(request: Request):
    _require_admin(request)
    now = time.time()
    with _health_lock:
        health_snap = {k: dict(v) for k, v in _client_health.items()}
        ms_snap = dict(_CLIENT_MS)
        ejs_needed = _EJS.get("needed")
        probe_at = int(_EJS.get("at") or 0) or None
        probe_ms = _EJS.get("last_ms")

    def _state(c):
        lbl = _label(c)
        h = health_snap.get(lbl)
        ms = ms_snap.get(lbl)
        if not h:
            return {"label": lbl, "state": "novo", "fails": 0, "resting_s": 0,
                    "last_try_s_ago": None, "ms": ms}
        fails = int(h.get("fails") or 0)
        resting = fails >= CLIENT_FAIL_STREAK and now < float(h.get("until") or 0)
        lt = h.get("last_try") or 0
        return {"label": lbl,
                "state": "folga" if resting else "de pé",
                "fails": fails,
                "resting_s": max(0, int(float(h.get("until") or 0) - now)) if resting else 0,
                "last_try_s_ago": int(now - lt) if lt else None,
                "ms": ms}

    return {"clients": [_state(c) for c in _clients_full()],
            "cookies": bool(SETTINGS.get("use_cookies") and COOKIES_FILE.exists()),
            "preferido": _last_ok["label"],
            "race_wave": max(1, min(4, int(SETTINGS.get("race_wave") or RACE_WAVE))),
            "extract_timeout": max(5, min(90, int(SETTINGS.get("extract_timeout") or EXTRACT_TIMEOUT))),
            "po_token": bool(_POT_PLUGIN_OK),
            # ---- resultado dos "pre-tests" (sondagem medida, não chutada) ----
            "ejs": ejs_needed,
            "probe_at": probe_at,
            "probe_ms": probe_ms,
            "probe_running": _probe_lock.locked()}

@app.post("/api/clients/probe")
def clients_probe(request: Request):
    """Roda a sondagem AGORA (mede os clients com o vídeo-canário). Roda em
    segundo plano: a resposta volta na hora e o painel consulta /health."""
    _require_admin(request)
    if _probe_lock.locked():
        return {"ok": True, "started": False, "motivo": "já está medindo"}
    threading.Thread(target=_probe_engine, kwargs={"full": True}, daemon=True).start()
    return {"ok": True, "started": True}

@app.post("/api/clients/reset")
def clients_reset(request: Request):
    """Força TODOS os clients de volta à disputa na próxima faixa (folga zerada,
    'client preferido' esquecido, marcações 403 por vídeo limpas)."""
    _require_admin(request)
    with _health_lock:
        n = len(_client_health)
        _client_health.clear()
    with _cache_lock:
        b = len(_bad_clients)
        _bad_clients.clear()
    _last_ok["label"] = None
    print("🩺 saúde dos clients RESETADA pelo painel — todos voltam à disputa")
    return {"ok": True, "cleared": n, "bad_clients_cleared": b}

# ---------- Perfil & Sessão ----------
@app.get("/api/me")
def api_me(request: Request):
    u = _current_user(request)
    adm = bool(u.get("is_admin"))
    return {
        "ok": True,
        "id": u["id"],
        "name": u["name"],
        "isAdmin": adm,
        "is_admin": adm,
        "user": {"id": u["id"], "name": u["name"], "is_admin": adm}
    }

@app.post("/api/logout")
def api_logout():
    resp = Response(json.dumps({"ok": True}), media_type="application/json")
    resp.delete_cookie("sk", path="/", samesite="lax")
    return resp

# ---------- Favoritos (isolados por usuário) ----------
@app.get("/api/favorites")
def list_favorites(request: Request):
    u = _current_user(request)
    with db() as con:
        return [track_row(r) for r in con.execute(
            "SELECT video_id, title, artist, thumbnail, added_at FROM favorites WHERE user_id=? ORDER BY added_at DESC",
            (u["id"],))]

@app.post("/api/favorites/{video_id}")
def add_favorite(video_id: str, request: Request, title: str = "", artist: str = "", thumbnail: str = ""):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        con.execute("INSERT OR REPLACE INTO favorites (user_id, video_id, title, artist, thumbnail, added_at) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)",
                    (u["id"], video_id, title, artist, thumbnail))
    return {"ok": True}

@app.delete("/api/favorites/{video_id}")
def del_favorite(video_id: str, request: Request):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        con.execute("DELETE FROM favorites WHERE user_id=? AND video_id=?", (u["id"], video_id))
    return {"ok": True}

# ---------- Histórico (isolado por usuário) ----------
@app.get("/api/history")
def get_history(request: Request):
    u = _current_user(request)
    with db() as con:
        return [track_row(r) for r in con.execute(
            "SELECT video_id, title, artist, thumbnail, played_at FROM history WHERE user_id=? ORDER BY played_at DESC LIMIT 100",
            (u["id"],))]

@app.post("/api/history/{video_id}")
def add_history(video_id: str, request: Request, title: str = "", artist: str = "", thumbnail: str = ""):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        con.execute("""INSERT INTO history (user_id, video_id, title, artist, thumbnail, played_at, play_count)
                       VALUES (?,?,?,?,?,CURRENT_TIMESTAMP,1)
                       ON CONFLICT(user_id, video_id) DO UPDATE SET
                           title = COALESCE(NULLIF(excluded.title, ''), history.title),
                           artist = COALESCE(NULLIF(excluded.artist, ''), history.artist),
                           thumbnail = COALESCE(NULLIF(excluded.thumbnail, ''), history.thumbnail),
                           played_at = CURRENT_TIMESTAMP,
                           play_count = CASE WHEN COALESCE(history.play_count, 1) >= 1 THEN history.play_count + 1 ELSE 2 END""",
                    (u["id"], video_id, title, artist, thumbnail))
        if title:
            con.execute("UPDATE next_map SET title=?, artist=?, thumbnail=? WHERE user_id=? AND next_id=? AND (title IS NULL OR title='')",
                        (title, artist, thumbnail, u["id"], video_id))
    return {"ok": True}

@app.get("/api/stats")
def get_user_stats(request: Request, limit: int = Query(5, ge=1, le=20)):
    u = _current_user(request)
    uid = u["id"]
    with db() as con:
        totals = con.execute(
            """SELECT COUNT(*) AS unique_tracks,
                      COALESCE(SUM(CASE WHEN COALESCE(play_count, 1) > 1 THEN play_count ELSE 1 END), 0) AS total_plays,
                      COUNT(DISTINCT CASE WHEN TRIM(COALESCE(artist, '')) != '' THEN LOWER(TRIM(artist)) END) AS unique_artists
               FROM history WHERE user_id=?""",
            (uid,)
        ).fetchone()
        fav_c = con.execute("SELECT COUNT(*) AS c FROM favorites WHERE user_id=?", (uid,)).fetchone()["c"]
        top_t_rows = con.execute(
            """SELECT video_id, title, artist, thumbnail, played_at,
                      (CASE WHEN COALESCE(play_count, 1) > 1 THEN play_count ELSE 1 END) AS plays
               FROM history
               WHERE user_id=?
               ORDER BY plays DESC, played_at DESC
               LIMIT ?""",
            (uid, limit)
        ).fetchall()
        top_a_rows = con.execute(
            """SELECT TRIM(artist) AS artist_name,
                      SUM(CASE WHEN COALESCE(play_count, 1) > 1 THEN play_count ELSE 1 END) AS plays,
                      COUNT(*) AS tracks,
                      MAX(thumbnail) AS thumbnail
               FROM history
               WHERE user_id=? AND TRIM(COALESCE(artist, '')) != ''
               GROUP BY LOWER(TRIM(artist))
               ORDER BY plays DESC, tracks DESC, MAX(played_at) DESC
               LIMIT ?""",
            (uid, limit)
        ).fetchall()
    top_tracks = []
    for r in top_t_rows:
        item = track_row(r)
        item["plays"] = int(r["plays"] or 1)
        top_tracks.append(item)
    top_artists = [
        {
            "artist": r["artist_name"],
            "plays": int(r["plays"] or 0),
            "tracks": int(r["tracks"] or 0),
            "thumbnail": r["thumbnail"] or "",
        }
        for r in top_a_rows
    ]
    return {
        "total_plays": int(totals["total_plays"] or 0),
        "unique_tracks": int(totals["unique_tracks"] or 0),
        "unique_artists": int(totals["unique_artists"] or 0),
        "favorites_count": int(fav_c or 0),
        "top_tracks": top_tracks,
        "top_artists": top_artists,
    }

@app.delete("/api/history")
def clear_history(request: Request):
    u = _current_user(request)
    with db() as con:
        n = con.execute("SELECT COUNT(*) c FROM history WHERE user_id=?", (u["id"],)).fetchone()["c"]
        con.execute("DELETE FROM history WHERE user_id=?", (u["id"],))
    return {"ok": True, "removed": int(n or 0)}

@app.delete("/api/history/{video_id}")
def delete_history_item(video_id: str, request: Request):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        cur = con.execute("DELETE FROM history WHERE user_id=? AND video_id=?", (u["id"], video_id))
    return {"ok": True, "removed": max(0, cur.rowcount or 0)}

# ---------- Continuar ouvindo (o que o cache inteligente APRENDEU) ----------
@app.get("/api/smart/next/{video_id}")
def smart_next(video_id: str, request: Request, limit: int = Query(8, ge=1, le=20)):
    """O que o app aprendeu que você costuma ouvir DEPOIS desta faixa (next_map,
    alimentado pelas trocas de faixa reais isoladas por perfil). Retorna metadados duradouros."""
    if not VID_RE.match(video_id):
        raise HTTPException(400, "video_id inválido")
    u = _current_user(request)
    try:
        with db() as con:
            # 1. Busca primeiro no perfil do usuário atual
            rows = con.execute(
                "SELECT next_id, title, artist, thumbnail, n FROM next_map WHERE user_id=? AND prev_id=? ORDER BY n DESC LIMIT ?",
                (u["id"], video_id, limit)).fetchall()
            # 2. Fallback para outros perfis locais caso o usuário atual ainda não tenha histórico dessa faixa
            if not rows:
                rows = con.execute(
                    "SELECT next_id, title, artist, thumbnail, MAX(n) as n FROM next_map WHERE prev_id=? GROUP BY next_id ORDER BY n DESC LIMIT ?",
                    (video_id, limit)).fetchall()

            out = []
            for r in rows:
                nid = r["next_id"]
                title = r["title"] or ""
                artist = r["artist"] or ""
                thumb = r["thumbnail"] or ""
                if not title:
                    m = con.execute("SELECT title, artist, thumbnail FROM history WHERE user_id=? AND video_id=? LIMIT 1",
                                    (u["id"], nid)).fetchone()
                    if not m:
                        m = con.execute("SELECT title, artist, thumbnail FROM history WHERE video_id=? LIMIT 1",
                                        (nid,)).fetchone()
                    if not m:
                        m = con.execute("SELECT title, artist, thumbnail FROM favorites WHERE user_id=? AND video_id=? LIMIT 1",
                                        (u["id"], nid)).fetchone()
                    if m:
                        title = m["title"] or ""
                        artist = m["artist"] or ""
                        thumb = m["thumbnail"] or ""
                out.append({
                    "videoId": nid,
                    "n": int(r["n"] or 0),
                    "title": title,
                    "artist": artist,
                    "thumbnail": thumb or f"/api/thumb/{nid}",
                    "known": bool(title)
                })
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, _friendly_error(e, admin=_is_admin_req(request)))
    return {"seed": video_id, "tracks": out}

# ---------- Playlists locais (isoladas por usuário) ----------
@app.get("/api/playlists")
def list_playlists(request: Request):
    u = _current_user(request)
    with db() as con:
        playlists = [row(r) for r in con.execute("SELECT id, name FROM local_playlists WHERE user_id=? ORDER BY name", (u["id"],))]
        for p in playlists:
            p["items"] = [track_row(r) for r in con.execute(
                "SELECT * FROM playlist_items WHERE playlist_id=? ORDER BY position", (p["id"],))]
        return playlists

@app.post("/api/playlists")
def create_playlist(name: str, request: Request):
    u = _current_user(request)
    name = (name or "").strip()[:80]
    if not name:
        raise HTTPException(400, "o nome da playlist não pode ser vazio")
    with db() as con:
        con.execute("INSERT OR IGNORE INTO local_playlists(user_id, name) VALUES (?, ?)", (u["id"], name))
        r = con.execute("SELECT id FROM local_playlists WHERE user_id=? AND name=?", (u["id"], name)).fetchone()
    return {"ok": True, "id": r["id"] if r else None}

@app.delete("/api/playlists/{pid}")
def delete_playlist(pid: int, request: Request):
    u = _current_user(request)
    with db() as con:
        _require_playlist_owner(con, pid, u, allow_admin=True)
        con.execute("DELETE FROM local_playlists WHERE id=?", (pid,))
        con.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
    return {"ok": True}

@app.post("/api/playlists/{pid}/items/{video_id}")
def add_to_playlist(pid: int, video_id: str, request: Request, title: str = "", artist: str = "", thumbnail: str = ""):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        _require_playlist_owner(con, pid, u)
        pos = con.execute("SELECT COALESCE(MAX(position),0)+1 FROM playlist_items WHERE playlist_id=?",
                          (pid,)).fetchone()[0]
        con.execute("INSERT OR REPLACE INTO playlist_items VALUES (?,?,?,?,?,?)",
                    (pid, video_id, title, artist, thumbnail, pos))
    return {"ok": True}

@app.delete("/api/playlists/{pid}/items/{video_id}")
def remove_from_playlist(pid: int, video_id: str, request: Request):
    video_id = _valid_track_id(video_id)
    u = _current_user(request)
    with db() as con:
        _require_playlist_owner(con, pid, u)
        con.execute("DELETE FROM playlist_items WHERE playlist_id=? AND video_id=?", (pid, video_id))
    return {"ok": True}

# ---------- Estações (rádios nomeadas que ficam salvas, isoladas por usuário) ----------
def _station_row(r):
    d = row(r)
    if d:
        d["seedId"] = d.pop("seed_id", None)
        d["seedTitle"] = d.pop("seed_title", None)
        d["seedArtist"] = d.pop("seed_artist", None)
        d["seedThumb"] = d.pop("seed_thumb", None)
    return d

@app.get("/api/stations")
def list_stations(request: Request):
    u = _current_user(request)
    with db() as con:
        return [_station_row(r) for r in con.execute(
            "SELECT * FROM stations WHERE user_id=? ORDER BY name", (u["id"],))]

@app.post("/api/stations")
def create_station(data: dict, request: Request):
    """Cria uma estação a partir de uma faixa-semente do YouTube. Nome é
    obrigatório; criar a mesma semente 2x não duplica."""
    if not isinstance(data, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    name = str(data.get("name") or "").strip()[:80]
    vid = str(data.get("videoId") or "")
    if not name:
        raise HTTPException(400, "a estação precisa de um nome")
    if not VID_RE.match(vid):
        raise HTTPException(400, "videoId inválido — a estação nasce de uma faixa do YouTube")
    u = _current_user(request)
    with db() as con:
        dup = con.execute("SELECT id FROM stations WHERE user_id=? AND name=? AND seed_id=?",
                          (u["id"], name, vid)).fetchone()
        if dup:
            return {"ok": True, "id": dup["id"], "duplicate": True}
        cur = con.execute(
            "INSERT INTO stations(user_id, name, seed_id, seed_title, seed_artist, seed_thumb) VALUES (?,?,?,?,?,?)",
            (u["id"], name, vid, str(data.get("title") or ""), str(data.get("artist") or ""),
             str(data.get("thumbnail") or "")))
        sid = cur.lastrowid
    return {"ok": True, "id": sid}

@app.delete("/api/stations/{sid}")
def delete_station(sid: int, request: Request):
    u = _current_user(request)
    with db() as con:
        cur = con.execute("DELETE FROM stations WHERE id=? AND (user_id=? OR ?=1)",
                          (sid, u["id"], u.get("is_admin", 0)))
    if not cur.rowcount:
        raise HTTPException(404, "Estação não encontrada")
    return {"ok": True}

@app.post("/api/playlists/{pid}/reorder")
def reorder_playlist(pid: int, body: dict, request: Request):
    """Reordena as faixas de uma playlist: corpo {"order": [videoId, ...]}.
    IDs que não estiverem no corpo mantêm a posição relativa que já tinham."""
    if not isinstance(body, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    order = body.get("order")
    if not isinstance(order, list):
        raise HTTPException(400, "corpo deve ser {\"order\": [videoId, ...]}")
    u = _current_user(request)
    with db() as con:
        _require_playlist_owner(con, pid, u)
        for i, vid in enumerate(order):
            vid = str(vid or "")
            if VID_RE.match(vid) or UP_RE.match(vid):
                con.execute("UPDATE playlist_items SET position=? WHERE playlist_id=? AND video_id=?",
                            (i + 1, pid, vid))
    return {"ok": True}

@app.post("/api/playlists/{pid}/items_bulk")
def add_items_bulk(pid: int, body: dict, request: Request):
    """Importação em lote (playlist inteira do YouTube): {"tracks": [{videoId, ...}]}.
    IDs inválidos são ignorados; a ordem enviada é preservada."""
    if not isinstance(body, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    tracks = body.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        raise HTTPException(400, "corpo deve ser {\"tracks\": [...]}")
    tracks = tracks[:500]
    u = _current_user(request)
    n = 0
    with db() as con:
        _require_playlist_owner(con, pid, u)
        pos = con.execute("SELECT COALESCE(MAX(position),0) FROM playlist_items WHERE playlist_id=?",
                          (pid,)).fetchone()[0]
        for t in tracks:
            if not isinstance(t, dict):
                continue
            vid = str(t.get("videoId") or "")
            # aceita faixas do YouTube E uploads locais (up_…): playlists mistas
            if not (VID_RE.match(vid) or UP_RE.match(vid)):
                continue
            pos += 1
            con.execute("INSERT OR REPLACE INTO playlist_items VALUES (?,?,?,?,?,?)",
                        (pid, vid, str(t.get("title") or ""), str(t.get("artist") or ""),
                         str(t.get("thumbnail") or ""), pos))
            n += 1
    return {"ok": True, "added": n}

# ---------- Playlists do YouTube via link (importar e/ou baixar) ----------
_PL_PREFIX_RE = re.compile(r"^(VL)?(PL|OLAK5uy_|RD|UU|LL|FL|TL)[A-Za-z0-9_-]{8,}$")

def _clean_playlist_id(pid: str) -> str:
    """Limpa e normaliza o ID da playlist, removendo pontuações e prefixo VL."""
    if not pid:
        return ""
    pid = str(pid).strip().rstrip(".,;/")
    # YouTube Music frequentemente embute VL antes do ID real da lista (ex: VLPL... ou VLOLAK...)
    if pid.startswith("VL") and (pid.startswith("VLPL") or pid.startswith("VLOLAK") or pid.startswith("VLRD") or len(pid) > 16):
        pid = pid[2:]
    return pid

def _playlist_id_from_url(s: str) -> str | None:
    """ID de playlist de um link do YouTube/YT Music (?list=…) ou o ID cru (PL…/OLAK5uy_…)."""
    if not s:
        return None
    s = str(s).strip().strip("'\"<>.,;")
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", s)
    if m:
        return _clean_playlist_id(m.group(1))
    m_browse = re.search(r"/(?:browse|playlist)/(?:VL)?([A-Za-z0-9_-]{8,})", s)
    if m_browse:
        return _clean_playlist_id(m_browse.group(1))
    if _PL_PREFIX_RE.match(s):
        return _clean_playlist_id(s)
    return None

def _extract_video_id_from_url(s: str) -> str | None:
    """Tenta extrair um videoId de 11 caracteres de URLs do YouTube se houver."""
    if not s:
        return None
    m = re.search(r"(?:[?&]v=|/v/|youtu\.be/|/embed/|/watch\?v=)([A-Za-z0-9_-]{11})", str(s))
    return m.group(1) if m else None

def _pl_fetch_flat(pid: str, vid_fallback: str | None = None, cap: int = 500) -> dict:
    """Metadados + faixas em modo FLAT (rápido: uma requisição, sem extrair cada vídeo)."""
    clean_pid = _clean_playlist_id(pid)

    # 1. Se for rádio dinâmica / mix (RD...) do YouTube Music:
    if clean_pid.startswith("RD"):
        vid = vid_fallback
        if not vid and clean_pid.startswith("RDAMVM") and len(clean_pid) >= 17:
            vid = clean_pid[6:17]
        if vid and VID_RE.match(vid):
            try:
                res = yt.get_watch_playlist(vid)
                tracks = []
                for t in (res.get("tracks") or []):
                    if not isinstance(t, dict):
                        continue
                    v = t.get("videoId")
                    if not v:
                        continue
                    artists = t.get("artists")
                    art = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict)) if isinstance(artists, list) else (t.get("byline") or "YouTube")
                    dur = t.get("length") or t.get("duration") or ""
                    thumbs = t.get("thumbnails") or []
                    thumb = (thumbs[-1].get("url") if thumbs else "") or f"/api/thumb/{v}"
                    tracks.append({
                        "videoId": v,
                        "title": t.get("title") or "Sem título",
                        "artist": art or "YouTube",
                        "thumbnail": thumb,
                        "duration": str(dur)
                    })
                if tracks:
                    return {
                        "id": pid,
                        "title": res.get("title") or f"Mix Rádio ({vid})",
                        "uploader": "YouTube Music",
                        "total": len(tracks),
                        "tracks": tracks[:cap]
                    }
            except Exception as ytm_err:
                logger.debug(f"ytmusicapi get_watch_playlist falhou para mix {clean_pid}: {ytm_err}")

    # 2. Extração via yt-dlp (rápido e compatível com todas as playlists públicas/não-listadas)
    opts = _base_ydl_opts()
    opts.update({
        "noplaylist": False,
        "extract_flat": "in_playlist",
        "playlistend": cap,          # playlist gigante não derruba o app
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/playlist?list={clean_pid}", download=False)
    tracks = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        vid = e.get("id")
        if not vid:
            continue
        dur = e.get("duration")
        dur_s = f"{int(dur // 60)}:{int(dur % 60):02d}" if isinstance(dur, (int, float)) and dur else ""
        thumbs = e.get("thumbnails") or []
        thumb = (thumbs[-1].get("url") if thumbs else "") or e.get("thumbnail") \
                or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"
        tracks.append({"videoId": vid, "title": e.get("title") or "Sem título",
                       "artist": e.get("uploader") or e.get("channel") or "YouTube",
                       "thumbnail": f"/api/thumb/{vid}", "duration": dur_s})
    return {"id": pid, "title": (info or {}).get("title") or f"Playlist {pid}",
            "uploader": (info or {}).get("uploader") or (info or {}).get("channel") or "",
            "total": (info or {}).get("playlist_count") or len(tracks), "tracks": tracks}

_pl_pool = cf.ThreadPoolExecutor(max_workers=2)   # separado: playlist grande não trava busca/extração

@app.get("/api/ytplaylist")
def get_yt_playlist(request: Request, url: str = Query(..., min_length=3)):
    _check_rate_limit(request, "ytplaylist")
    pid = _playlist_id_from_url(url)
    vid = _extract_video_id_from_url(url)
    if not pid:
        if vid:
            raise HTTPException(400, f"O link informado é de uma música/vídeo individual ({vid}), não de uma playlist. "
                                     f"Para ouvi-la ou adicioná-la a uma playlist local, use a barra de busca acima!")
        raise HTTPException(400, "Não reconheci uma playlist nesse link — use a URL contendo ?list=… "
                                 "(do YouTube ou YouTube Music) ou o ID cru (ex: PL… ou OLAK5uy_…).")

    try:
        data = _pl_pool.submit(_pl_fetch_flat, pid, vid).result(timeout=90)
    except cf.TimeoutError:
        raise HTTPException(504, "O YouTube demorou mais de 90 segundos para carregar esta playlist. Tente novamente em instantes.")
    except Exception as e:
        err_msg = str(e)
        low = err_msg.lower()
        if "does not exist" in low or "not found" in low or "unavailable" in low:
            if len(pid) < 18 and pid.startswith("PL"):
                detail = (f"A playlist '{pid}' não foi encontrada no YouTube. "
                          f"O ID parece estar cortado/incompleto (apenas {len(pid)} caracteres, "
                          f"enquanto playlists normais do YouTube costumam ter ~34 caracteres). "
                          f"Verifique se você copiou o link inteiro.")
            else:
                detail = f"A playlist '{pid}' não foi encontrada no YouTube (pode ter sido excluída ou o link está incorreto)."
            raise HTTPException(404, detail)
        elif "private" in low or "privada" in low:
            raise HTTPException(403, f"A playlist '{pid}' está configurada como PRIVADA no YouTube. "
                                     f"Altere a privacidade para 'Não listada' ou 'Pública' no YouTube para poder importá-la.")
        elif "unviewable" in low:
            raise HTTPException(400, "Este tipo de lista dinâmica/mix do YouTube Music não pode ser exportado diretamente. "
                                     "Dica: experimente salvar as faixas em uma playlist comum no YouTube antes de importar.")
        elif "sign in to confirm" in low or "bot" in low:
            raise HTTPException(429, "O YouTube limitou temporariamente as requisições deste servidor (verificação anti-bot). "
                                     "Aguarde alguns minutos ou adicione cookies.txt no painel.")
        else:
            raise HTTPException(400, _friendly_error(e, admin=_is_admin_req(request)))

    if not data.get("tracks"):
        raise HTTPException(404, "A playlist foi encontrada, mas não contém faixas públicas disponíveis.")

    data["capped"] = (data.get("total") or 0) > len(data["tracks"])
    return data

# --- baixar a playlist inteira em subpasta (job em segundo plano) ---
_pl_jobs: dict[str, dict] = {}
_pl_jobs_lock = threading.Lock()
_pl_dl_pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="pl_dl")

def _pl_safe_folder(name: str) -> str:
    safe = "".join(c for c in (name or "").strip() if c.isalnum() or c in " -_()").strip()[:60]
    return safe or "playlist"

def _prune_pl_jobs():
    now = time.time()
    with _pl_jobs_lock:
        old = [k for k, j in _pl_jobs.items() if now - j.get("created", now) > 2 * 3600]
        for k in old:
            _pl_jobs.pop(k, None)
        while len(_pl_jobs) > 12:
            _pl_jobs.pop(next(iter(_pl_jobs)), None)

def _job_snapshot(job: dict) -> dict:
    snap = {k: job.get(k) for k in ("id", "status", "total", "done", "failed", "current", "folder")}
    snap["errors"] = list(job.get("errors") or [])[-10:]
    return snap

def _ws_emit_job(job: dict):
    uid = int(job.get("user_id") or 0)
    loop = _ws_loop
    if uid <= 0 or loop is None or loop.is_closed():
        return
    payload = {"type": "job_progress", "job": _job_snapshot(job)}
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    try:
        if running is loop:
            loop.create_task(_ws_hub.send_user(uid, payload))
        else:
            asyncio.run_coroutine_threadsafe(_ws_hub.send_user(uid, payload), loop)
    except Exception:
        pass

def _run_pl_download(job: dict, folder: Path, tracks: list):
    """Baixa as faixas UMA POR VEZ na subpasta (gentil com o YouTube, status no job)."""
    folder.mkdir(parents=True, exist_ok=True)
    job["folder"] = str(folder.relative_to(DATA))
    job["status"] = "baixando…"
    _ws_emit_job(job)
    for i, t in enumerate(tracks):
        if job.get("cancel"):
            job["status"] = "cancelada"
            _ws_emit_job(job)
            return
        vid = str(t.get("videoId") or "")
        name = t.get("title") or vid
        job["current"] = f"{i + 1}/{len(tracks)} · {name}"
        _ws_emit_job(job)
        if not VID_RE.match(vid):
            job["failed"] += 1
            job["errors"].append(f"{name}: id inválido")
        else:
            try:
                _download_to_dir(vid, folder, name)
            except Exception as e:
                job["failed"] += 1
                job["errors"].append(f"{name}: {str(getattr(e, 'detail', None) or e)[:140]}")
        job["done"] += 1
        if len(job["errors"]) > 40:
            del job["errors"][:-40]
        _ws_emit_job(job)
    job["status"] = "cancelada" if job.get("cancel") else ("concluída" if not job["failed"] else "concluída com erros")
    _ws_emit_job(job)

def _pl_download_thread(job: dict, pid: str, tracks, folder_name: str):
    if job.get("cancel"):
        job["status"] = "cancelada"
        _ws_emit_job(job)
        return
    try:
        if not tracks:   # frontend não mandou a lista → busca flat agora
            job["status"] = "buscando faixas…"
            _ws_emit_job(job)
            data = _pl_fetch_flat(pid)
            tracks = data["tracks"]
            folder_name = folder_name or data["title"]
            job["total"] = len(tracks)
            _ws_emit_job(job)
        if not tracks:
            job["status"] = "erro"
            job["errors"].append("playlist veio vazia")
            _ws_emit_job(job)
            return
        folder = DL_DIR / "playlists" / _pl_safe_folder(folder_name or f"Playlist {pid}")
        _run_pl_download(job, folder, tracks)
    except Exception as e:
        job["status"] = "erro"
        job["errors"].append(str(e)[:200])
        _ws_emit_job(job)

@app.post("/api/ytplaylist/download")
def ytplaylist_download(body: dict, request: Request):
    u = _require_admin(request)
    _check_rate_limit(request, "download")
    if not isinstance(body, dict):
        raise HTTPException(400, "o corpo deve ser um objeto JSON")
    pid = _playlist_id_from_url(str(body.get("url") or ""))
    if not pid:
        raise HTTPException(400, "Não reconheci uma playlist nesse link (?list=… ou ID cru).")
    tracks = body.get("tracks") if isinstance(body, dict) else None
    if isinstance(tracks, list) and tracks:
        tracks = [t for t in tracks if isinstance(t, dict) and t.get("videoId")][:500]
    else:
        tracks = None
    jid = uuid.uuid4().hex[:10]
    job = {"id": jid, "user_id": u["id"], "status": "na fila…", "total": len(tracks or []), "done": 0, "failed": 0,
           "current": "", "folder": "", "cancel": False, "errors": [], "created": time.time()}
    _prune_pl_jobs()
    with _pl_jobs_lock:
        _pl_jobs[jid] = job
    _ws_emit_job(job)
    _pl_dl_pool.submit(_pl_download_thread, job, pid, tracks, str(body.get("folder") or ""))
    return {"ok": True, "jobId": jid}

@app.get("/api/ytplaylist/job/{jid}")
def ytplaylist_job(jid: str, request: Request):
    u = _require_admin(request)
    with _pl_jobs_lock:
        job = _pl_jobs.get(jid)
        if not job:
            raise HTTPException(404, "job não encontrado")
        if job.get("user_id") not in (None, u["id"]) and not u.get("is_admin"):
            raise HTTPException(403, "Acesso negado a este job")
        snap = _job_snapshot(job)
    return snap

@app.post("/api/ytplaylist/job/{jid}/cancel")
def ytplaylist_job_cancel(jid: str, request: Request):
    u = _require_admin(request)
    with _pl_jobs_lock:
        job = _pl_jobs.get(jid)
        if not job:
            raise HTTPException(404, "job não encontrado")
        if job.get("user_id") not in (None, u["id"]) and not u.get("is_admin"):
            raise HTTPException(403, "Acesso negado a este job")
        job["cancel"] = True
    _ws_emit_job(job)
    return {"ok": True}

@app.post("/api/playlists/{pid}/download")
def download_saved_playlist(pid: int, request: Request):
    """Baixa uma playlist SALVA da aba Playlists direto pra subpasta
    downloads/playlists/<nome>/ — mesmo sistema de jobs do link do YouTube.
    Assim a playlist continua baixável depois de importada/adicionada."""
    u = _require_admin(request)
    _check_rate_limit(request, "download")
    with db() as con:
        pl = row(_require_playlist_owner(con, pid, u))
        tracks = [track_row(r) for r in con.execute(
            "SELECT * FROM playlist_items WHERE playlist_id=? ORDER BY position", (pid,))]
    if not tracks:
        raise HTTPException(400, "Playlist vazia — não tem o que baixar")
    jid = uuid.uuid4().hex[:10]
    job = {"id": jid, "user_id": u["id"], "status": "na fila…", "total": len(tracks), "done": 0, "failed": 0,
           "current": "", "folder": "", "cancel": False, "errors": [], "created": time.time()}
    _prune_pl_jobs()
    with _pl_jobs_lock:
        _pl_jobs[jid] = job
    _ws_emit_job(job)
    _pl_dl_pool.submit(_pl_download_thread, job, "", tracks, pl["name"])
    return {"ok": True, "jobId": jid, "total": len(tracks)}

# ---------- Downloads ----------
_dl_active: set = set()   # vídeo_ids em download agora (evita baixar o mesmo 2x)
_dl_lock = threading.Lock()

def _existing_download(safe: str, d: Path = None):
    d = d or DL_DIR
    for ext in (".mp3", ".m4a", ".webm", ".opus"):
        p = d / (safe + ext)
        if p.is_file() and p.stat().st_size > 0:
            return p.name
    return None

def _download_from_cache(video_id: str, meta: dict, key: str, out_dir: Path):
    """Promove cache/{vid}.audio → downloads/ (apontamento do Argon): se a faixa
    já foi OUVIDA inteira, o áudio está no disco — converter localmente evita
    re-baixar do YouTube (mais rápido, imune a anti-bot, zero rede).
    Com FFmpeg: MP3 na qualidade do painel COM TAGS ID3 (título/artista saem do
    meta do cache — apontamento do gemini 3.8: o player do carro/celular mostra
    o nome certo). Sem FFmpeg: cópia crua (m4a/opus).
    TRANSAÇÃO (gemini 3.8): o _disk_lock cobre SÓ a cópia rápida do .audio pra
    uma fonte privada — o _cache_evict nunca mais apaga o arquivo no meio do
    promote (antes, se o eviction corresse entre o lookup e o copyfile, caía no
    FileNotFoundError e o fluxo fugia pro yt-dlp à toa). O FFmpeg (lento) roda
    DEPOIS, sem segurar trava — senão congelava cache/eviction/streaming por
    até 600s. Retorna None em qualquer pane → o fluxo cai pro yt-dlp de sempre."""
    audio, _ = _cache_paths(video_id)
    src = out_dir / f"{key}.{uuid.uuid4().hex[:6]}.csrc"
    try:
        ct = (meta.get("content_type") or "").lower()
        ext = ".m4a" if "mp4" in ct else (".webm" if "webm" in ct else ".m4a")
        q = str(SETTINGS.get("mp3_quality") or "192")
        title = str(meta.get("title") or "")[:200]
        artist = str(meta.get("artist") or "")[:200]
        # fonte privada: trava o _disk_lock só na cópia (rápida), solta, e o
        # resto roda sobre a cópia — intocável pelo eviction
        with _disk_lock:
            shutil.copyfile(audio, src)
        try:
            if shutil.which("ffmpeg"):
                final = out_dir / f"{key}.mp3"
                tmp = out_dir / f"{key}.{uuid.uuid4().hex[:6]}.part"
                r = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                                    "-i", str(src), "-vn", "-codec:a", "libmp3lame",
                                    "-b:a", f"{q}k",
                                    "-id3v2_version", "3",   # v2.3 = compat com player de carro/rádio
                                    "-metadata", f"title={title}",
                                    "-metadata", f"artist={artist}",
                                    # -f mp3 OBRIGATÓRIO: o ffmpeg escolhe o muxer pela
                                    # EXTENSÃO do destino — e o temporário termina em
                                    # ".part" → "Unable to choose an output format" →
                                    # era ESTE o motivo do promote falhar no SEU log
                                    # (KWUUUglrgho, diagnosticado pelo gemini 3.8)
                                    "-f", "mp3", str(tmp)],
                                   capture_output=True, text=True, timeout=600)
                if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                    os.replace(tmp, final)
                    _dl_index_add(video_id, final)
                    print(f"⬇ {video_id}: salvo direto do CACHE (mp3 {q}k + tags ID3, zero YouTube)")
                    return {"file": final.name, "cached": True, "source": "cache"}
                tmp.unlink(missing_ok=True)
                # por que o ffmpeg falhou? sem o stderr no log a gente nunca soube
                # (caso real do seu log: KWUUUglrgho — gemini 3.8 pediu o diagnóstico)
                err = (r.stderr or "").strip()[:200] or f"código de saída {r.returncode}"
                print(f"⚠️ ffmpeg falhou no promote de {video_id}: {err} — sigo com cópia crua")
            final = out_dir / f"{key}{ext}"
            tmp = out_dir / f"{key}.{uuid.uuid4().hex[:6]}.part"
            shutil.copyfile(src, tmp)
            os.replace(tmp, final)
            _dl_index_add(video_id, final)
            print(f"⬇ {video_id}: salvo direto do CACHE ({ext} cru, zero YouTube)")
            return {"file": final.name, "cached": True, "source": "cache"}
        finally:
            src.unlink(missing_ok=True)   # a fonte privada nunca vira lixo
    except Exception as e:
        print(f"⚠️ promote cache→download falhou ({video_id}): {str(e)[:120]} — sigo pro yt-dlp")
        try:
            for p in out_dir.glob(f"{key}.*.part"):
                p.unlink(missing_ok=True)
            src.unlink(missing_ok=True)
        except Exception:
            pass
        return None

def _download_to_dir(video_id: str, out_dir: Path, title_hint: str = "") -> dict:
    """Baixa um vídeo (MP3 via FFmpeg, ou m4a cru) em out_dir — usado pelo download
    individual e pelo download de playlist inteira (subpasta por playlist).
    Novos arquivos ganham sufixo ' [videoId]': dois vídeos com o MESMO título
    não se sobrescrevem mais (bug da colisão de nomes). Downloads antigos, sem
    o sufixo, continuam sendo encontrados pela 2ª verificação."""
    if not VID_RE.match(video_id or ""):
        raise HTTPException(400, "video_id inválido")
    safe = "".join(c for c in title_hint if c.isalnum() or c in " -_()")[:80].strip() or video_id
    key = f"{safe} [{video_id}]"
    # já baixado antes? responde na hora sem passar pelo yt-dlp
    # (o 2º clique no mesmo vídeo dava 500 por "has already been downloaded")
    cached = _existing_download(key, out_dir) or _existing_download(safe, out_dir)
    if cached:
        _dl_index_add(video_id, out_dir / cached)
        return {"file": cached, "cached": True}
    with _dl_lock:
        if video_id in _dl_active:
            raise HTTPException(409, "este vídeo já está baixando — aguarda uns segundos")
        _dl_active.add(video_id)
    try:
        # Já ouviu essa música? O áudio completo pode estar no cache — promove
        # DIRETO do disco (MP3 via FFmpeg local ou cópia cru): nem fala com o
        # YouTube. Vale pra download individual E pra playlist inteira.
        hit = _cache_lookup(video_id)
        if hit:
            made = _download_from_cache(video_id, hit, key, out_dir)
            if made:
                return made
        out = str(out_dir / f"{key}.%(ext)s")
        has_ffmpeg = shutil.which("ffmpeg") is not None
        post = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                 "preferredquality": str(SETTINGS.get("mp3_quality") or "192")}] if has_ffmpeg else []
        opts = _base_ydl_opts()
        opts.update({
            "skip_download": False,
            "format": "bestaudio/best" if has_ffmpeg else "bestaudio[ext=m4a]/best",
            "outtmpl": out,
            "postprocessors": post,
        })
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
                name = ydl.prepare_filename(info)
            if has_ffmpeg:
                name = os.path.splitext(name)[0] + ".mp3"
            _dl_index_add(video_id, Path(name))
            return {"file": os.path.basename(name), "cached": False}
        except Exception as e:
            # yt-dlp reclamou mas o arquivo existe (nome/extensão divergente): devolve ok
            cached = _existing_download(safe, out_dir)
            if cached:
                _dl_index_add(video_id, out_dir / cached)
                return {"file": cached, "cached": True}
            raise
    finally:
        with _dl_lock:
            _dl_active.discard(video_id)

_DL_EXTS = (".mp3", ".m4a", ".webm", ".opus")

@app.post("/api/download/{video_id}")
def download(video_id: str, request: Request, title: str = Query("")):
    _require_admin(request)
    _check_rate_limit(request, "download")
    try:
        return {"ok": True, **_download_to_dir(video_id, DL_DIR, title)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, _friendly_error(e, admin=_is_admin_req(request)))

@app.get("/api/downloads")
def list_downloads():
    """Arquivos soltos em downloads/ — [{name, videoId}] (videoId vem do índice;
    downloads antigos, anteriores ao índice, voltam com videoId null)."""
    with _dl_index_lock:
        _dl_index_load()
        rev = {str(rec.get("file") or "").replace("\\", "/").lower(): v for v, rec in _dl_index.items()}
    data_res = DATA.resolve()
    out = []
    for f in sorted(DL_DIR.iterdir(), key=lambda x: x.name.lower()):
        if not f.is_file() or f.name.startswith("."):
            continue
        rel = str(f.resolve().relative_to(data_res)).replace("\\", "/").lower()
        out.append({"name": f.name, "videoId": rev.get(rel)})
    return out

@app.get("/downloads/{name}")
def get_download(name: str):
    p = (DL_DIR / name).resolve()
    if not p.is_file() or p.parent != DL_DIR.resolve() or p.name.startswith(".") or p.suffix.lower() not in _DL_EXTS:
        raise HTTPException(404)
    return FileResponse(p, filename=p.name)

@app.get("/api/downloads/folders")
def downloads_folders():
    """Subpastas de playlists baixadas (downloads/playlists/<nome>/).
    Cada arquivo vem com videoId quando conhecido (índice de downloads)."""
    root = DL_DIR / "playlists"
    out = []
    with _dl_index_lock:
        _dl_index_load()
        rev = {str(rec.get("file") or "").replace("\\", "/").lower(): v for v, rec in _dl_index.items()}
    data_res = DATA.resolve()
    if root.is_dir():
        for d in sorted(root.iterdir(), key=lambda x: x.name.lower()):
            if not d.is_dir():
                continue
            files = []
            for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                if f.is_file() and f.suffix.lower() in (".mp3", ".m4a", ".webm", ".opus"):
                    rel = str(f.resolve().relative_to(data_res)).replace("\\", "/").lower()
                    files.append({"name": f.name, "videoId": rev.get(rel)})
            out.append({"name": d.name, "count": len(files), "files": files})
    return out

@app.delete("/api/downloads/folders/{folder}")
def delete_download_folder(folder: str, request: Request):
    """Exclui a subpasta inteira de uma playlist baixada (com trava de travessia:
    só vale pasta FILHA DIRETA de downloads/playlists/)."""
    _require_admin(request)
    base = (DL_DIR / "playlists").resolve()
    fdir = (DL_DIR / "playlists" / folder).resolve()
    if fdir.parent != base or not fdir.is_dir():
        raise HTTPException(404, "Pasta não encontrada")
    n = sum(1 for f in fdir.iterdir() if f.is_file())
    shutil.rmtree(fdir)
    # tira do índice as faixas que apontavam para essa pasta (nada de "fantasmas")
    with _dl_index_lock:
        _dl_index_load()
        dead = [v for v, rec in _dl_index.items()
                if str(rec.get("file", "")).replace("\\", "/").startswith("downloads/playlists/")
                and not (DATA / rec["file"]).is_file()]
        for v in dead:
            _dl_index.pop(v, None)
        if dead:
            _dl_index_save()
    return {"ok": True, "removed": n}

@app.get("/downloads/playlists/{folder}/{name}")
def get_pl_download(folder: str, name: str):
    base = (DL_DIR / "playlists").resolve()
    fdir = (base / folder).resolve()
    if fdir.parent != base:          # bloqueia ../ e trapaça de caminho
        raise HTTPException(404)
    p = (fdir / name).resolve()
    if not p.is_file() or p.parent != fdir or p.name.startswith(".") or p.suffix.lower() not in _DL_EXTS:
        raise HTTPException(404)
    return FileResponse(p, filename=p.name)

def _dl_index_remove_file(rel_path: str) -> int:
    """Tira do índice todo vídeo cujo arquivo baixado era rel_path (nada de fantasma).
    Comparação tolerante: barra invertida OU normal e case-insensitive — no Windows
    o _dl_index_add grava "downloads\\x.mp3" e a rota de delete manda
    "downloads/x.mp3"; antes disso a entrada não era achada e virava fantasma
    (apontamento do gemini 3.8)."""
    with _dl_index_lock:
        _dl_index_load()
        alvo = str(rel_path or "").replace("\\", "/").strip().lower()
        dead = [v for v, rec in _dl_index.items()
                if str(rec.get("file", "")).replace("\\", "/").lower() == alvo]
        for v in dead:
            _dl_index.pop(v, None)
        if dead:
            _dl_index_save()
        return len(dead)

@app.delete("/api/downloads/{name}")
def delete_download_file(name: str, request: Request):
    """Exclui UMA música avulsa de downloads/ (apontamento do Argon: só existia
    DELETE de pasta inteira e de cache — não dava pra apagar um arquivo só)."""
    _require_admin(request)
    p = (DL_DIR / name).resolve()
    if p.parent != DL_DIR.resolve() or not p.is_file():
        raise HTTPException(404, "Arquivo não encontrado")
    if p.suffix.lower() not in _DL_EXTS:
        raise HTTPException(400, "Isso não é um arquivo de música")
    p.unlink()
    # BASE.resolve() dos dois lados: no Windows o case do caminho resolvido pode
    # divergir do BASE "cru" e o relative_to levantava ValueError (500 no delete)
    n = _dl_index_remove_file(str(p.relative_to(DATA.resolve())).replace("\\", "/"))
    return {"ok": True, "indexed": n}

@app.delete("/api/downloads/folders/{folder}/{name}")
def delete_download_folder_file(folder: str, name: str, request: Request):
    """Idem, para um arquivo DENTRO de downloads/playlists/<pasta>/."""
    _require_admin(request)
    base = (DL_DIR / "playlists").resolve()
    fdir = (base / folder).resolve()
    if fdir.parent != base or not fdir.is_dir():
        raise HTTPException(404, "Pasta não encontrada")
    p = (fdir / name).resolve()
    if p.parent != fdir or not p.is_file():
        raise HTTPException(404, "Arquivo não encontrado")
    if p.suffix.lower() not in _DL_EXTS:
        raise HTTPException(400, "Isso não é um arquivo de música")
    p.unlink()
    n = _dl_index_remove_file(str(p.relative_to(DATA.resolve())).replace("\\", "/"))
    return {"ok": True, "indexed": n}

# ---------- Suas músicas (upload de arquivos de FORA do YouTube) ----------
from metadata_service import (
    UP_EXT,
    UP_MAX_MB,
    UP_DIR_MAX_MB,
    deezer_guess as _deezer_guess,
    itunes_guess as _itunes_guess,
    meta_candidates as _meta_candidates,
    is_safe_url as _is_safe_url,
    safe_get as _safe_get,
    dl_art as _dl_art,
    up_write_tags as _up_write_tags,
    clean_file_stem as _clean_file_stem,
    up_meta as _up_meta,
)

@app.post("/api/uploads")
def upload_tracks(request: Request, files: list[UploadFile] = File(...)):
    """Importa arquivos de áudio do computador para a biblioteca (dedupe por
    conteúdo: o mesmo arquivo enviado 2x não duplica)."""
    _require_admin(request)
    import hashlib
    added, dup, errs = 0, 0, []
    imported = []   # faixas novas no formato do frontend (pra jogar na playlist aberta)
    for uf in files[:20]:
        name = uf.filename or "audio"
        ext = Path(name).suffix.lower()
        if ext not in UP_EXT:
            errs.append(f"{name}: formato não suportado")
            continue
        try:
            used_mb = sum(f.stat().st_size for f in UP_DIR.iterdir() if f.is_file()) / (1024 * 1024)
            if used_mb > UP_DIR_MAX_MB:
                errs.append("Cota de armazenamento de uploads esgotada (limite 10 GB)")
                break
        except Exception:
            pass
        # grava em streaming (1MB por vez): não segura 300MB na RAM durante o upload
        tmp = UP_DIR / f".{uuid.uuid4().hex[:10]}.part"
        h = hashlib.sha1()
        size = 0
        too_big = False
        try:
            with tmp.open("wb") as out:
                while True:
                    chunk = uf.file.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > UP_MAX_MB * 1048576:
                        too_big = True
                        break
                    h.update(chunk)
                    out.write(chunk)
        except Exception as e:
            errs.append(f"{name}: {str(e)[:80]}")
            tmp.unlink(missing_ok=True)
            continue
        finally:
            try:
                uf.file.close()
            except Exception:
                pass
        if too_big:
            tmp.unlink(missing_ok=True)
            errs.append(f"{name}: passa de {UP_MAX_MB} MB")
            continue
        uid = "up_" + h.hexdigest()[:10]
        p = UP_DIR / f"{uid}{ext}"
        with db() as con:
            if con.execute("SELECT 1 FROM uploads WHERE id=?", (uid,)).fetchone():
                dup += 1
                tmp.unlink(missing_ok=True)
                continue
        try:
            os.replace(tmp, p)
            meta = _up_meta(p, fallback_name=name)
            # tags incompletas → busca Deezer + iTunes e adota o melhor candidato
            guess_used = False
            ar = "" if meta["artist"] == "Minhas músicas" else meta["artist"]
            if meta["title"] and (not meta["album"] or not ar or not meta["art"]
                                  or not meta["from_tags"] or not meta["year"]):
                cands = _meta_candidates(meta["title"], ar, meta["dur"])
                g = cands[0] if cands else None
                if g:
                    if not meta["from_tags"]:
                        # nome veio do ARQUIVO (sem tags): adota o oficial da busca
                        if g["title"]:
                            meta["title"] = g["title"]
                        if g["artist"]:
                            meta["artist"] = g["artist"]
                        if g["album"]:
                            meta["album"] = g["album"]
                        if g.get("year"):
                            meta["year"] = g["year"]
                        if not meta["art"]:
                            meta["art"] = _dl_art(g["art_url"])
                        # grava as tags oficiais no arquivo (fica certo pra sempre)
                        _up_write_tags(p, title=meta["title"], artist=meta["artist"],
                                       album=meta["album"], year=meta["year"],
                                       genre=meta["genre"])
                    else:
                        # tags existem: só preenche o que falta
                        if not meta["album"] and g["album"]:
                            meta["album"] = g["album"]
                        if not ar and g["artist"]:
                            meta["artist"] = g["artist"]
                        if not meta["year"] and g.get("year"):
                            meta["year"] = g["year"]
                        if not meta["art"]:
                            meta["art"] = _dl_art(g["art_url"])
                    guess_used = True
            art = None
            if meta["art"]:
                try:
                    ap = UP_DIR / f"{uid}.art.jpg"
                    ap.write_bytes(meta["art"])
                    art = str(ap.relative_to(DATA))
                except Exception:
                    art = None
            with db() as con:
                con.execute("""INSERT INTO uploads (id, file, title, artist, album, dur, art, added, year, genre)
                               VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?)""",
                            (uid, str(p.relative_to(DATA)), meta["title"], meta["artist"],
                             meta["album"], meta["dur"], art, meta["year"], meta["genre"]))
            added += 1
            imported.append({"videoId": uid, "title": meta["title"], "artist": meta["artist"],
                             "album": meta["album"], "thumbnail": f"/api/local/{uid}/art" if art else ""})
            print(f"⬆️ upload: {meta['title']} — {meta['artist']} ({size / 1048576:.1f} MB)"
                  + (" · metadados via iTunes" if guess_used else ""))
        except Exception as e:
            try:
                p.unlink(missing_ok=True)
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            errs.append(f"{name}: {str(e)[:80]}")
    if not added and not dup:
        raise HTTPException(400, "; ".join(errs) or "nada pra importar")
    return {"ok": True, "added": added, "duplicates": dup, "errors": errs, "tracks": imported}

@app.get("/api/uploads")
def list_uploads():
    with db() as con:
        rows = con.execute(
            "SELECT id,title,artist,album,dur,art,year,genre FROM uploads ORDER BY added DESC, id").fetchall()
    return [{"id": r["id"], "title": r["title"], "artist": r["artist"],
             "album": r["album"], "dur": r["dur"], "art": bool(r["art"]),
             "year": r["year"] or 0, "genre": r["genre"] or ""} for r in rows]

@app.get("/api/uploads/guess")
def upload_guess(title: str = "", artist: str = ""):
    """Sugestão de metadados online (Deezer + iTunes): capa, artista, álbum, ano."""
    if len((title or "").strip()) < 2:
        raise HTTPException(400, "título curto demais pra buscar")
    out = _meta_candidates(title, artist)
    if not out:
        return {"ok": True, "results": []}
    return {"ok": True, "results": out}

@app.post("/api/uploads/{uid}/edit")
def edit_upload(uid: str, body: dict, request: Request):
    """Edita título/artista/álbum do upload: grava no banco E nas tags do
    arquivo (MP3/MP4/FLAC), baixa e embute a capa se vier art_url."""
    _require_admin(request)
    if not UP_RE.match(uid):
        raise HTTPException(400, "id inválido")
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON inválido")
    title = str(body.get("title") or "").strip()[:200]
    artist = str(body.get("artist") or "").strip()[:200]
    album = str(body.get("album") or "").strip()[:200]
    genre = str(body.get("genre") or "").strip()[:80]
    try:
        year = int(str(body.get("year") or "0")[:4] or 0)
    except Exception:
        year = 0
    if year and not 1000 <= year <= 2100:
        year = 0
    art_url = str(body.get("art_url") or "").strip()
    if not title:
        raise HTTPException(400, "título não pode ficar vazio")
    with db() as con:
        rec = con.execute("SELECT file, art FROM uploads WHERE id=?", (uid,)).fetchone()
        if not rec:
            raise HTTPException(404, "upload não encontrado")
    p = DATA / rec["file"]
    if not p.is_file():
        raise HTTPException(404, "arquivo sumiu do disco")
    art_bytes = _dl_art(art_url) if art_url else None
    art_col = rec["art"]
    if art_bytes:
        try:
            ap = UP_DIR / f"{uid}.art.jpg"
            ap.write_bytes(art_bytes)
            art_col = str(ap.relative_to(DATA))
        except Exception:
            art_bytes = None
    _up_write_tags(p, title=title, artist=artist, album=album, art=art_bytes,
                   year=year, genre=genre)
    with db() as con:
        con.execute("UPDATE uploads SET title=?, artist=?, album=?, art=?, year=?, genre=? WHERE id=?",
                    (title, artist, album, art_col, year, genre, uid))
    return {"ok": True, "title": title, "artist": artist, "album": album,
            "year": year, "genre": genre,
            "thumbnail": f"/api/local/{uid}/art" if art_col else ""}

@app.delete("/api/uploads/{uid}")
def delete_upload(uid: str, request: Request):
    _require_admin(request)
    if not UP_RE.match(uid):
        raise HTTPException(400, "id inválido")
    with db() as con:
        rec = con.execute("SELECT file, art FROM uploads WHERE id=?", (uid,)).fetchone()
        if not rec:
            raise HTTPException(404, "upload não encontrado")
        con.execute("DELETE FROM favorites WHERE video_id=?", (uid,))
        con.execute("DELETE FROM history WHERE video_id=?", (uid,))
        con.execute("DELETE FROM playlist_items WHERE video_id=?", (uid,))
        con.execute("DELETE FROM uploads WHERE id=?", (uid,))
    for fn in {rec["file"], rec["art"]}:
        if fn:
            try:
                (DATA / fn).unlink(missing_ok=True)
            except Exception:
                pass
    return {"ok": True}

@app.get("/api/local/{uid}")
def stream_local(uid: str, request: Request):
    """Toca um upload direto do disco, com Range — mesma qualidade de resposta
    do /api/stream, só que sem encostar na internet."""
    if not UP_RE.match(uid):
        raise HTTPException(400, "id inválido")
    with db() as con:
        rec = con.execute("SELECT file FROM uploads WHERE id=?", (uid,)).fetchone()
    if not rec:
        raise HTTPException(404, "upload não encontrado")
    p = (DATA / rec["file"]).resolve()
    if UP_DIR.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return _serve_file(p, request.headers.get("range"))

@app.get("/api/local/{uid}/art")
def local_art(uid: str):
    if not UP_RE.match(uid):
        raise HTTPException(400, "id inválido")
    with db() as con:
        rec = con.execute("SELECT art FROM uploads WHERE id=?", (uid,)).fetchone()
    if not rec or not rec["art"]:
        raise HTTPException(404, "sem capa embutida")
    p = (DATA / rec["art"]).resolve()
    if p.parent != UP_DIR.resolve() or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})

# ---------- Manutenção do yt-dlp ----------
def _print_version_note():
    """Avisa se o yt-dlp estiver velho demais (o YouTube quebra versões antigas o tempo todo)."""
    try:
        v = yt_dlp.version.__version__
        parts = [int(x) for x in v.split(".")[:3]]
        idade = (datetime.date.today() - datetime.date(*parts)).days
        if idade > 90:
            print(f"\n⚠️ Seu yt-dlp está DESATUALIZADO ({v}, {idade} dias).\n"
                  f"   O YouTube muda a API toda semana — atualize: pip install -U yt-dlp\n")
        else:
            print(f"  yt-dlp {v} ✓")
    except Exception:
        pass

def _auto_update_ytdlp():
    def run():
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
                               capture_output=True, text=True, timeout=600)
            if r.returncode == 0:
                print("🔄 yt-dlp atualizado. Reinicie o app para usar a nova versão.")
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()

def _probe_search():
    """Testa a busca do YT Music no boot: se está quebrada, o log diz POR QUÊ
    (o 'falhou ()' vazio do meio da sessão não ajuda ninguém a diagnosticar)."""
    def run():
        try:
            yt.search("teste", filter="songs", limit=1, ignore_spelling=False)
            print("  🔎 busca YT Music ✓")
        except Exception as e:
            print(f"\n  ⚠️ Busca via YT Music FALHOU no boot ({type(e).__name__}: {str(e) or 'sem mensagem'})")
            print("     As buscas vão usar o plano B (yt-dlp, um pouco mais lento). Causas comuns:")
            print("       - firewall/antivírus bloqueando music.youtube.com")
            print("       - rede/DNS com problema para alcançar o Google")
            print("       - ytmusicapi desatualizado → pip install -U ytmusicapi\n")
    threading.Thread(target=run, daemon=True).start()

# ---- "Pre-tests" de arranque ----------------------------------------------
# Mede os clients com um vídeo-canário ~6s depois de subir (e para se alguém já
# estiver tocando). O resultado decide a ORDEM dos clients e se o solucionador
# JS remoto é necessário — nas medições ele custava ~3s por faixa.
# Desligue com PROBE_ON_BOOT=0 (útil em testes automatizados).
if os.environ.get("PROBE_ON_BOOT", "1") != "0":
    threading.Thread(target=_probe_boot, daemon=True).start()

if __name__ == "__main__":
    import uvicorn
    HOST = os.environ.get("HOST", "0.0.0.0")   # 0.0.0.0 = abre pra rede local (celular, TV etc.)
    PORT = int(os.environ.get("PORT", "8787"))
    _print_version_note()
    _probe_search()
    if AUTO_UPDATE_YTDLP:
        print("🔄 AUTO_UPDATE_YTDLP=1 → atualizando o yt-dlp em segundo plano...")
        _auto_update_ytdlp()
    if SETTINGS.get("cloudflare_tunnel") or os.environ.get("ENABLE_TUNNEL") == "1" or os.environ.get("CLOUDFLARE_TUNNEL") == "1" or "--tunnel" in sys.argv:
        print("  ☁️  Iniciando Túnel Cloudflare em segundo plano...")
        _start_cloudflared_tunnel(PORT)
    print("\n  🎵 StremMusic rodando — build 2026-10-25.2")
    print("     (2026-10-25.2: PRE-TESTS no arranque — mede os clients e decide o solucionador JS ·")
    print("      EJS virou plano B: -4,1s medidos por faixa · 1º client sozinho na frente, paralelo só no resgate ·")
    print("      layout automático, modo noturno e modo leve na interface)")
    print("     (2026-10-25.1: cache não guarda recorte de Range · servidor PO Token em :4416 · arranque sem import-string)")
    print(f"  💾 cache local: {'ativo' if SETTINGS.get('cache_enabled') else 'desativado'}"
          f" — {SETTINGS.get('cache_limit_mb')} MB em {CACHE_DIR}")
    print(f"  🔐 fechadura: {'LIGADA — só quem pareou pelo QR entra' if SETTINGS.get('pairing_required') else 'desligada (padrão)'}"
          f" · painel de pareamento (QR pro celular): http://127.0.0.1:{PORT}/painel")
    print(f"  🔑 PO Token (bgutil): {'ativo — 403 do YouTube mitigado' if _POT_PLUGIN_OK else 'INDISPONÍVEL (pip install bgutil-ytdlp-pot-provider)'}")
    if HOST in ("0.0.0.0", "::"):
        try:
            _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _s.connect(("8.8.8.8", 80))          # não envia nada: só descobre o IP local
            _ip = _s.getsockname()[0]
            _s.close()
        except Exception:
            _ip = "127.0.0.1"
        print(f"  📶 no PC:      http://127.0.0.1:{PORT}")
        print(f"  📶 na rede:    http://{_ip}:{PORT}   ← use esse no celular/outros aparelhos")
        print("     (se não abrir, autorize o Python/Node no Firewall do Windows)")
    else:
        print(f"  🌐 http://127.0.0.1:{PORT}")
    print()
    # reload só com RELOAD=1 (desenvolvimento): em servidor ligado 24/7 o watcher
    # é um risco a mais (reinicia no meio de um stream) e consome memória à toa
    if os.environ.get("RELOAD") == "1":
        # reload exige o import-string (o watcher reimporta o módulo pelo nome)
        uvicorn.run("app:app", host=HOST, port=PORT, reload=True)
    else:
        # Objeto em vez do import-string: `uvicorn.run("app:app")` reimporta o
        # módulo PELO NOME e depende de a pasta do app estar no sys.path. Em
        # Python portátil/embutido (._pth, `python -P`, PYTHONSAFEPATH=1) ela não
        # está e o app morre com "Error loading ASGI app. Could not import
        # module app" antes de abrir a porta. Passando o objeto, já importado
        # aqui em cima, isso não pode mais acontecer.
        uvicorn.run(app, host=HOST, port=PORT)
