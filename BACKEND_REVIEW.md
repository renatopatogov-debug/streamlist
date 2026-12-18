# Revisão do backend — StremMusic (FastAPI + yt-dlp + SQLite)

**Escopo lido:** `app.py` (rotas, auth, painel, WebSocket, túnel, banco, stream, downloads, uploads, configurações), `painel_ui.py`, `metadata_service.py` (`is_safe_url`), `deploy/`, `requirements*.txt`, `.gitignore`.
**Não li a fundo:** motor de extração do yt-dlp (`app.py` ~1470–2200), evicção do cache, jobs de download de playlist, `discover_service.py`, `hifi_service.py`, `lyrics_service.py`. Nada foi medido sob carga e nenhuma exploração foi tentada; os riscos de concorrência e de ataque abaixo são **por leitura do código**.

## Veredito em 3 linhas
- **Bom:** a base é cuidadosa: travessia de caminho tratada, SSRF com revalidação em redirect, escrita atômica de settings/índice, upload em streaming com teto, rotas destrutivas só para admin, rate limit por bucket, SQLite em WAL com índices.
- **Mais machuca:** o app liga um túnel público com a fechadura **desligada por padrão**, deixa processos `cloudflared` órfãos que mantêm URLs públicas vivas, e confia em "veio de localhost = admin" sem validar `Host`/`Origin`.
- **Fazer primeiro:** (1) túnel só com fechadura ligada, (2) matar `cloudflared` ao sair e no arranque, (3) allowlist de `Host` + checagem de `Origin` no `/ws` e em métodos que alteram dados.

## O que já está bem feito
| Área | Evidência |
| --- | --- |
| Travessia de caminho | `resolve()` + checagem de pai em downloads/uploads (`app.py:5097-5208`) |
| SSRF | `is_safe_url` + redirects revalidados a cada salto (`app.py:3429-3442`, `metadata_service.py:92`) |
| Persistência | `os.replace` atômico em settings e índice (`app.py:1839-1847`, `221-227`) |
| Upload | leitura em blocos de 1 MB, teto por arquivo e cota total (`app.py:5246-5275`) |
| Permissões | `_require_admin` em settings, cache, apagar downloads, upload |
| Cookie de sessão | `httponly`, `samesite=lax`, `secure` conforme HTTPS/proxy confiável (`app.py:754-760`) |
| Resiliência | timeout padrão em toda chamada `requests` (`_TimeoutSession`), circuit breaker de busca, fallback de clients |
| Segredos fora do git | `settings.json`, `*.db`, `cookies.txt` no `.gitignore`; nenhum rastreado |

## Achados

**[Alto] Túnel público com a fechadura desligada**
- O quê: `pairing_required` nasce `False` (`app.py:1806`) e o túnel sobe sozinho no arranque se `cloudflare_tunnel` estiver ativo (bloco `__main__`). O painel real mostrava ao mesmo tempo "☁️ Túnel Ativo" e "🔓 Aberto na rede local".
- Por quê: quem tiver a URL `*.trycloudflare.com` entra como "Convidado" (id 0) e pode buscar, tocar (extração yt-dlp = CPU e banda do PC do dono) e usar o proxy de rádio. O texto "rede local" engana: com túnel, é a internet.
- Correção: ao ligar o túnel (painel e boot) forçar `pairing_required=True`; no painel, trocar o selo por "🔓 Aberto — o túnel está exposto" enquanto as duas condições valerem.

**[Alto] `cloudflared` órfão mantém URLs públicas vivas**
- O quê: existem 6 `cloudflared.exe` de 13 a 16/dez cujos processos-pai **não existem mais** (conferido por PID). Cada um é um túnel para `127.0.0.1:8787`.
- Onde: `subprocess.Popen` sem Job Object/PID file (`app.py:456-465`); a limpeza depende de `atexit` (`:565`), que não roda ao fechar o console, matar o processo ou cair a luz. (Correção: o `deno` do bgutil também sobrevive ao app, mas isso é **intencional** — mantém o cache de tokens entre execuções — então não foi alterado.)
- Por quê: toda vez que o app volta a ouvir na 8787, as URLs antigas passam a apontar para ele, com a fechadura desligada.
- Correção: gravar `DATA/.cloudflared.pid` e matar o PID anterior no arranque; no Windows, atribuir o filho a um Job Object com `KILL_ON_JOB_CLOSE`; no Linux, `preexec_fn` com `prctl(PR_SET_PDEATHSIG)`.

**[Alto] "Localhost = admin" sem validar `Host` nem `Origin`**
- O quê: qualquer requisição cujo IP resolvido é 127.0.0.1 vira admin (`app.py:603-627`, `670`). O `_check_csrf` compara `Origin` com `Host` (`:1148-1162`), o que passa igual sob DNS rebinding, e só existe nas rotas `/painel`. Rotas `/api/*` que alteram dados não checam nada (ex.: `POST /api/cache/warm`, `/api/clients/reset`, `/api/download/{id}`). O `/ws` aceita qualquer `Origin` (`:936-947`).
- Por quê: uma página aberta no navegador do dono pode conectar em `ws://127.0.0.1:8787/ws` como "PC Principal", ver a faixa atual e mandar `cmd` (play, volume, `playTrack`). Via rebinding, também chega ao painel.
- Correção: middleware com allowlist de `Host` (localhost, 127.0.0.1, IPs da LAN, host do túnel, `ALLOWED_HOSTS` do ambiente); rejeitar `Origin` externo em WebSocket e em POST/PUT/DELETE de `/api/*`.

**[Médio] Pool de threads compartilhado pode travar a API toda**
- O quê: cerca de 190 rotas `def` síncronas rodam no pool padrão do AnyIO (40 threads). `/api/stream` e `/api/resolve` ficam bloqueados enquanto extraem (até o `extract_timeout`, 10–60 s) e ainda fazem `time.sleep(2.0)` (`app.py:3743`). O limite é 90 req/min **por IP**, não por extrações simultâneas.
- Por quê: poucas pessoas trocando de faixa ao mesmo tempo podem ocupar as 40 threads e fazer favoritos, histórico e playlists "congelarem".
- Correção: semáforo de extrações simultâneas (ex.: 6) com `503 + Retry-After` imediato; bucket próprio e menor para o pré-aquecimento `/api/resolve`. Validar com teste de carga antes de mexer no limite do AnyIO.

**[Médio] `/api/radios/stream` é um proxy aberto**
- O quê: aceita qualquer URL pública, sem rate limit, sem teto de conexões simultâneas e sem limite de bytes (`app.py:3424-3467`). Além disso `is_safe_url` resolve o DNS e depois o `requests` resolve de novo (TOCTOU de DNS rebinding, `metadata_service.py:92-114`).
- Correção: aceitar só URLs que o próprio servidor entregou (HMAC na URL em `/api/radios/search` ou checagem em `live_radio_favs`); semáforo de N streams; conectar no IP já validado.

**[Médio] WebSocket sem limites e fora do `APP_TOKEN`**
- O quê: convidados (uid 0) podem criar salas "Ouvir juntos" sem limite e entrar por código de 6 hex (16,7 mi combinações) sem throttle; nenhum limite de conexões ou de mensagens/s (`app.py:1018-1065`). `/ws` não está em `protegido` do `_auth_guard` (`:283`).
- Correção: exigir uid > 0 para `lt_*`; limite de salas e conexões por IP; token bucket por conexão; código com 8+ caracteres; incluir `/ws` no `APP_TOKEN`.

**[Médio] Excluir usuário deixa dados dele no banco**
- O quê: `painel_delete_user` apaga favoritos, histórico, next_map, estações e playlists, mas **não** `podcast_subs`, `podcast_progress` nem `live_radio_favs` (`app.py:1204-1217` vs tabelas em `:1402-1434`). A confirmação diz "todos os seus favoritos/histórico".
- Correção: apagar as três tabelas na mesma transação; a longo prazo, `FOREIGN KEY ... ON DELETE CASCADE` com `PRAGMA foreign_keys=ON`.

**[Médio] Binários e dependências sem verificação nem versão fixa**
- O quê: `cloudflared` vem de `releases/latest/download/...` e é executado sem checksum (`app.py:368-426`); o Dockerfile clona o `bgutil` no HEAD; `requirements*.txt` só usa `>=` (yt-dlp, fastapi, uvicorn).
- Por quê: uma versão ruim ou um release comprometido entra no próximo arranque; o build não é reproduzível.
- Correção: fixar versão e SHA-256 do `cloudflared`; fixar tag/commit do bgutil; `requirements.lock` (ou `pip-compile`) com yt-dlp atualizado de forma controlada.

**[Médio] Erros crus vão para o navegador**
- O quê: `_friendly_error` devolve `str(e)[:600]` + dicas de console (`app.py:2900-2912`, usado em `:3747`, `:3767`). Pode incluir caminho local ou URL de proxy (`YT_PROXY` com usuário:senha) e instruções como `pip install -U yt-dlp` mostradas a convidados.
- Correção: logar o detalhe no servidor e mandar ao cliente só mensagem amigável + código; dica técnica só para admin.

**[Médio] SQLite: pragmas por conexão e migrações frágeis**
- O quê: cada chamada abre uma conexão (`app.py:1243`), mas `synchronous=NORMAL` só vale na conexão do `init_db` (`:1258`); `foreign_keys` nunca é ligado; migrações por `PRAGMA table_info` sem versão e com `DROP TABLE` (`:1318-1390`).
- Correção: `PRAGMA user_version` + lista ordenada de migrações em `BEGIN IMMEDIATE`; aplicar `busy_timeout`, `synchronous` e `foreign_keys` em todo `connect`.

**[Médio] Manutenção: monólito difícil de evoluir com segurança**
- O quê: `app.py` tem 5.563 linhas, 222 funções, 10 `global`, 124 `except Exception` (56 com `pass` mudo), 68 `print` contra 1 chamada de `logger`. Testes são um único script custom de 1.577 linhas (sem pytest, sem CI, sem `.github`). Comentários de histórico ("fix glm", "apontamento do gemini") ficam no código. `"testclient"` é tratado como localhost em produção (`:663-671`).
- Correção: quebrar com `APIRouter` (auth/painel, ws, stream, cache, biblioteca, downloads/uploads); logging com níveis e rotação; migrar os testes para pytest + GitHub Actions; tirar `testclient` do caminho de produção (injetar por variável de teste).

**Observações menores:** `_candidate_ips()` é chamado duas vezes por abertura do painel (`app.py:1132`, dois `ipconfig` de até 5 s); o comentário do limite de cache diz 50–1024 e o código aceita até 10240 (`:1797` vs `:3869`); rate limit existe só em search/stream/ytplaylist/download; o token do admin é a `pair_key` e viaja em `?sk=` (histórico/QR; mitigado por `Referrer-Policy`); `/api/uploads` e downloads são visíveis a todos os perfis (decisão de produto, vale dizer ao usuário); sem `Content-Security-Policy`.

## Plano
**Fazer agora (poucas linhas, risco alto):**
1. Túnel liga a fechadura e o painel avisa quando está aberto (achado 1).
2. PID file / Job Object para `cloudflared` e `deno`; matar órfãos no arranque (achado 2).
3. Middleware de allowlist de `Host` + `Origin` no WS e em métodos mutáveis (achado 3).
4. Apagar as 3 tabelas que faltam na exclusão de usuário (achado 7).

**Fazer depois:** semáforo de extrações e bucket do `/api/resolve`; whitelist/HMAC no proxy de rádio; limites no WS; fixar versões e checksum; erro sem detalhe técnico; versão de schema do SQLite; modularização e CI.

**Deixar em paz:** o motor de clients/PO Token e a ordem de tentativas (calibrado com medições reais nos comentários); a estrutura de downloads/índice; o modelo "perfis por QR" em si.

## Status das correções "Fazer agora" (aplicadas em 17/dez/2026)
| # | Correção | Onde | Verificação |
| --- | --- | --- | --- |
| 1 | `_start_cloudflared_tunnel` liga a fechadura (`_lock_for_tunnel`); painel mostra "⚠️ Aberto · túnel exposto à internet" se o dono destrancar | `app.py`, `painel_ui.py` | teste 23 (fechadura + selo) |
| 2 | Filho `cloudflared` preso a um Job Object (Windows, `KILL_ON_JOB_CLOSE`) / `PDEATHSIG` (Linux) + `DATA/.cloudflared.pid` com limpeza no arranque | `app.py` (`_bind_child_lifetime`, `_spawn_kwargs`, `_reap_stale_cloudflared`) | Teste real no Windows: matar o app à força **deixa** o filho vivo sem o Job e **encerra** o filho com o Job |
| 3 | Allowlist de `Host` + `Origin` == `Host` para clientes locais, em HTTP (métodos não-GET) e no `/ws`; `ALLOWED_HOSTS` para domínios próprios | `app.py` (`_host_allowed`, `_origin_matches_host`, `_pair_guard`, `ws_endpoint`) | teste 23 (HTTP, WS, remoto não afetado) |
| 4 | Exclusão de usuário apaga `podcast_subs`, `podcast_progress`, `live_radio_favs` | `app.py` (`painel_delete_user`) | teste 23 |

### Segunda leva (itens médios)
| Achado | Correção | Onde |
| --- | --- | --- |
| Pool de threads | Teto de extrações simultâneas (`STREAM_EXTRACT_MAX`, padrão 10): sem vaga em 15 s o `/api/stream` responde 503 + `Retry-After`; `/api/resolve` (pré-aquecimento) nunca espera, só devolve `url: null` | `_acquire_extract_gate`, `stream`, `resolve` |
| Proxy de rádio aberto | Só abre URLs que o servidor entregou na busca (TTL 6 h) ou que estão em favoritas; rate limit próprio (20/min) e teto de 8 streams (`RADIO_STREAMS_MAX`), vaga devolvida pelo gerador **e** por `BackgroundTask` | `api_radios_stream`, `_radio_url_known` |
| WebSocket | Teto de 20 conexões/IP, 200 salas, token bucket 20 msgs/s por conexão, queda após 8 códigos errados, código de sala com 8 chars, `/ws` agora respeita `APP_TOKEN` | `ws_endpoint` |
| Erros crus | `_friendly_error` loga o detalhe no servidor; convidado recebe texto genérico; admin vê o erro com proxy/caminhos redigidos + dicas | `_friendly_error`, `_redact` |
| Supply chain | `cloudflared` fixo em 2026.12.1 com SHA-256 (digest do GitHub) conferido antes de executar; Dockerfile com `bgutil` fixo em 2.0.2 (servidor e plugin juntos) | `_CLOUDFLARED_SHA256`, `deploy/Dockerfile` |
| SQLite | `PRAGMA synchronous=NORMAL` em toda conexão | `db()` |
| CI | GitHub Actions rodando `tests/test_smoke.py` em Ubuntu e Windows | `.github/workflows/tests.yml` |
| Menores | `_candidate_ips` 1x + cache de 30 s no painel; comentário do limite de cache corrigido | `painel`, `_load_settings` |

**Ressalvas honestas:**
- **Migrações do SQLite:** relendo, o `DROP TABLE` das migrações roda dentro da transação aberta pelo `INSERT` anterior (o Python não faz commit implícito antes de DDL), então elas são menos frágeis do que eu escrevi. Não criei um sistema de versão sem ter migração nova para rodar.
- **`requirements*.txt` continua com `>=`:** o yt-dlp precisa atualizar sempre; fixar quebraria o app quando o YouTube mudar. Só o `cloudflared` e o `bgutil` foram fixados.
- **macOS:** o download automático do `cloudflared` foi removido (o asset oficial é `.tgz` e o link antigo dava 404); use `brew install cloudflared`.
- **Resíduo no proxy de rádio:** o `is_safe_url` ainda resolve o DNS e o `requests` resolve de novo (TOCTOU). A lista de URLs conhecidas reduz muito a superfície, mas não elimina.
- **Modularização do `app.py`** não foi feita (mudança grande, pede sessão própria).

### Terceira leva (velocidade de reprodução + fechamento)
| Achado | Correção | Onde |
| --- | --- | --- |
| 1ª reprodução leva 6–11 s (yt-dlp: página + player JS + PO Token) | **Faixa rápida**: chamada direta ao InnerTube com o client `ANDROID_VR`, sem PO Token. Medido aqui: **~1 s** (stream completo: 3,2 s vs ~9 s antes) quando o YouTube libera o vídeo; se não liberar (`LOGIN_REQUIRED`), cai no caminho de sempre, sem mudança (6–8 s). Auto-desliga quando o acerto cai abaixo de 25% (sonda a cada 60 s); `DIRECT_INNERTUBE=0` desliga; entra no `avoid` após 403 | `_extract_direct_vr`, `_direct_wanted`, `_extract` |
| Clique em faixa fora do top 3 esperava a extração inteira | **Pré-aquecimento por intenção**: mouse parado 200 ms numa faixa já chama `/api/resolve` (limitado pelo teto de 3 vagas e por balde próprio de 60/min, para não gastar o do play) | `static/app.js` (final), `resolve` |
| DNS rebinding no `is_safe_url` (TOCTOU) | `safe_get`: resolve **uma vez**, valida todos os IPs e conecta no IP validado (SNI/certificado seguem o nome). Usado no proxy de rádio e no download de capas. Teste com servidor local prova o pin (e falha se o gancho for removido) | `metadata_service.safe_get` |
| Sem visão do estado do servidor | `/api/health`: público = vivo + uptime; admin = extrações/limites em uso, salas/conexões WS, acerto da faixa rápida, versão do yt-dlp | `api_health` |
| Testes só em script único | pytest: `tests/conftest.py`, `test_engine.py`, `test_net_safety.py` e `test_legacy_smoke.py` (roda o script antigo de 180 verificações num subprocesso). `requirements-dev.txt`, `pytest.ini` | `tests/` |
| Dependências com `>=` | `constraints.txt` com as versões testadas (yt-dlp fica solto de propósito), usado no Dockerfile e na CI | `constraints.txt` |

**Correção posterior (uso real):** o pré-aquecimento por hover foi **removido**. Somado ao `/api/resolve` e ao pré-cache, ele disparava várias extrações ao mesmo tempo e elas estouravam o tempo (502). Agora o `/api/resolve` roda 1 por vez e cede a vez ao play.

**Atualização (medição posterior):** a faixa rápida passou a usar o client `VISIONOS` com `visitorData`: URL em ~0,15 s (5 de 5 vídeos). O `android_vr` passou a dar 403 no CDN e saiu. Os números de `android_vr` abaixo são históricos.

**Rotas alternativas investigadas (e por que não entraram):**
- **Piped:** a instância pública e a lista oficial estavam fora do ar nos testes.
- **Invidious:** de 6 instâncias listadas, só 1 respondeu (e sem API habilitada). Além de instável, mandaria o ID de cada faixa para um terceiro e serviria o áudio por ele. Não vale como padrão.
- **Client iOS direto:** responde `OK`, mas sem URLs de áudio (exige PO Token/SABR). **`android_music` e `tv_embedded`:** `LOGIN_REQUIRED`/sem streams neste IP.
- Nesta máquina a faixa rápida acertou 1 de 5 vídeos testados (o resto caiu em "bot check" do YouTube para este IP). Em IP residencial limpo ou com `cookies.txt` a taxa deve ser maior, mas não medi.

**Não feito, de propósito:**
- **Modularização do `app.py`** (APIRouter): mudança grande e de alto risco; só com a suíte pytest crescendo primeiro. Proponho como sessão própria.
- **Pool de conexões SQLite:** abrir conexão custa microssegundos perto de qualquer rota de rede; sem ganho medido, não mexi.
- **Logs estruturados:** há centenas de `print`; trocar tudo é ruído sem benefício imediato. O `/api/health` cobre o diagnóstico.
- **Migração integral do script legado para pytest:** as 180 verificações dependem de estado compartilhado; ficam sob `test_legacy_smoke.py`. Tudo novo nasce em pytest.

Os 6 `cloudflared` órfãos já existentes **não** são tocados por essa correção (não têm PID file): precisam ser fechados à mão uma vez.

## Não consegui verificar
- Comportamento sob carga real (threads, tempo de extração, uso de memória).
- Se o ataque por rebinding/WS cross-site funciona nos navegadores atuais (a leitura mostra que o servidor não impede).
- `desktop.py` (se o modo janela usa `HOST=127.0.0.1`), `discover_service.py`, `hifi_service.py`, `lyrics_service.py` e a lógica de evicção do cache.
- A imagem Docker (o próprio `Dockerfile` diz que não foi testada).
