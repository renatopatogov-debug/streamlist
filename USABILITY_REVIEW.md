# Revisão de usabilidade — StremMusic (player web/PWA + Painel do Host)

**Modo:** Padrão, sem entrevista (suposições declaradas abaixo). **Base:** só leitura de código; nada foi visto renderizado.

## Veredito em 3 linhas
- **Bom:** a base é sólida. Há skip-link, `lang="pt-BR"`, `aria-label` nos botões de ícone, modais com `role=dialog`, estados vazios com texto útil, skeletons, confirmação antes de apagar, `prefers-reduced-motion` e modo "Leve". Contraste de texto é bom (todos os pares medidos ≥ 4.9:1).
- **Mais machuca:** no celular (≤ 900px) o cabeçalho inteiro some (status de conexão, Dispositivos/Controle Remoto, tema, perfil), o mini-player perde favoritar/EQ/sleep/letra, e o indicador de foco some em campos e sliders (teclado).
- **Fazer primeiro:** (1) devolver ao celular um jeito visível de chegar em Dispositivos/offline; (2) restaurar foco visível em busca, inputs e sliders; (3) pedir confirmação em "Renovar QR" no painel.

## Perfil (inferido, não confirmado)
- **Produto:** player de música self-hosted (YouTube Music via yt-dlp), PWA, multiusuário por QR, controle remoto entre aparelhos, túnel 4G/5G. (README + código)
- **Quem usa:** (a) o **host**, no PC Windows, que administra `/painel`; (b) **amigos/família**, no celular, que chegam por QR e nunca leram nada. (inferido)
- **Tarefas principais:** 1) achar e tocar uma música; 2) guardar/organizar (favoritar, playlist, baixar offline); 3) host: dar acesso a alguém (criar perfil, QR, túnel).
- **Restrições assumidas:** identidade escura com acento rosa, stack HTML/CSS/JS puro + FastAPI, 3 temas (Padrão/Aurora/Noturno).

## Percurso das tarefas
| Tarefa | Passos/toques | Onde trava |
| --- | --- | --- |
| Tocar uma música (celular, 1ª vez) | Abrir pelo QR → home vazia com 8 chips de estilo → tocar chip **ou** digitar → tocar linha = 2–3 toques | Bom. Atrito: erros de rede dizem "O app.py está rodando?" (`app.js:485`), jargão para convidado |
| Favoritar a música que está tocando (celular) | Mini-player não tem coração → tocar no player p/ tela cheia → coração = 2 toques; ou achar a linha na lista → "⋯" → favoritar = 2 toques | Ação mais comum escondida (`app.css:1183`) |
| Ouvir no outro aparelho / ver quem está conectado (celular) | Ajustes → rolar → card "Aplicativo (PWA)" → Dispositivos = 3 toques + rolagem | Botão do cabeçalho some em ≤ 900px (`app.css:1141`); o selo de "tem aparelho online" também |
| Sleep timer / EQ (celular) | Tocar player → tela cheia → botão no canto superior direito, **ou** Ajustes → card PWA → botões | Dois caminhos, nenhum sinalizado no mini-player |
| Host cria acesso p/ amigo | `/painel` → digitar nome → "Criar Novo Login & QR Code" → mostrar QR | Fluxo bom (3 passos). Risco no "Renovar QR" sem confirmação |
| Apagar playlist (desktop) | Passar o mouse no card → lixeira 30px no canto → confirmar | Botão só aparece no hover; confirmação existe (bom) |

## Achados

**[Alto] Celular: cabeçalho inteiro desaparece**
- O quê: `.header-right, .chip { display:none !important }` esconde status Online/Offline, Dispositivos (com selo de peers), Painel do Host, perfil ativo e tema em ≤ 900px.
- Onde: `app.css:1141`; elementos em `index.html:116-135`.
- Por quê: o diferencial do produto (controle remoto, offline) fica invisível no aparelho onde mais se usa. Quem perde sinal não vê o aviso "Offline"; o app só joga a pessoa para a aba Offline no boot (`app.js:3368`).
- Correção: mostrar no cabeçalho mobile só 2 ícones de 44px: Dispositivos (com selo) e um ponto de status de rede (verde/amarelo, com `aria-label`). Tema e layout já estão em Ajustes. Em ≤ 900px: `.header-right{display:flex;gap:4px} .header-right > :not(#btn-remote):not(#net-chip){display:none}` e `#net-chip span#net-txt{display:none}`.

**[Alto] Foco do teclado some em busca, campos e sliders**
- O quê: `#search:focus{outline:none}` (`app.css:189`), `.plm-new input:focus{outline:none}` (`:778`), `.upm-fields input:focus{outline:none}` (`:815`) e `input[type=range]{outline:none}` (`:574`). O único indicador é uma borda a 25–28% de branco, ≈ 2:1 sobre o campo (estimado; precisa ≥ 3:1). Nos sliders a bolinha tem `width:0` fora do hover (`:583`), então a barra de progresso e o volume ficam sem nenhuma pista de foco.
- Por quê: quem usa teclado (o app anuncia atalhos) não sabe onde está; a regra global de `:focus-visible` em `:75` é anulada por essas.
- Correção:
  ```css
  #search:focus-visible, .plm-new input:focus-visible, .pl-create input:focus-visible, .upm-fields input:focus-visible
    { outline: 2px solid var(--txt-pure); outline-offset: 2px; }
  input[type=range]:focus-visible { outline: 2px solid var(--txt-pure); outline-offset: 4px; }
  input[type=range]:focus-visible::-webkit-slider-thumb { width: 12px; height: 12px; }
  input[type=range]:focus-visible::-moz-range-thumb { width: 12px; height: 12px; }
  ```
  (trocar `outline:none` por `outline-color: transparent` nas regras originais, ou remover.)

**[Alto] Painel: "Renovar QR" sem confirmação**
- O quê: "🔄 Renovar QR" é um `<form>` direto (`painel_ui.py:96-97`); "Excluir" tem diálogo (`:76-80`), este não.
- Por quê: um toque errado desloga todos os aparelhos da pessoa e invalida o QR já impresso ou enviado. A explicação só está no `title` (hover).
- Correção: reusar `_pCfm` com `data-confirm="Renovar o QR de {nome}? Os aparelhos já conectados serão desconectados e o QR antigo deixará de funcionar."` e rótulo do botão "Renovar".

**[Médio] Mini-player no celular esconde as ações do dia a dia**
- O quê: ≤ 900px oculta `.now-actions` (favoritar, playlist, rádio), anterior, aleatório, repetir, letra, EQ, sleep (`app.css:1182-1193`). Fica só play/próxima.
- Por quê: favoritar ou voltar uma faixa vira 2 toques; há quem nunca descubra que o toque no player abre a tela cheia (nada sinaliza).
- Correção: manter o coração (38px) no mini-player e adicionar um chevron "▴" discreto ou `aria-label="Abrir player"` no bloco `.now` (`app.js:2327`). Opcional: "Anterior" também.

**[Médio] Texto pequeno em elementos que importam**
- O quê: 21 ocorrências de 11–11.5px. Inclui os rótulos da barra inferior mobile (`app.css:1107`, 11px), tempos do player (`:569`), artista na fila (`:481`), rótulos de seção (`:127`). Cor `--dim` #94949e dá 6.6:1 (ok), mas o tamanho pesa no sol/cansado.
- Correção: piso de 12px para texto e 12px/600 nos rótulos da barra inferior; `.time` para 12px.

**[Médio] Erro técnico sem saída**
- O quê: `showError` (`app.js:492`) imprime o `e.message` cru em caixa vermelha, sem botão "Tentar de novo". Mensagem padrão: "Sem resposta do servidor. O app.py está rodando?" (`:485`).
- Por quê: convidados no 4G veem o nome de um arquivo Python e ficam sem ação; a única saída é trocar de aba.
- Correção: texto "Não consegui falar com o servidor. Verifique sua conexão e tente de novo." + `<button class="btn ghost sm" id="retry">Tentar de novo</button>` que re-executa a função que falhou (`loadTab`/`search`). Manter detalhe técnico num `<details>`.

**[Médio] Ações de linha só aparecem no hover (desktop)**
- O quê: `.t-actions button{opacity:0}` até hover/foco (`app.css:367-369`); play do card só em hover (`:289`); lixeira de playlist só em hover (`:421`).
- Por quê: o usuário novo não descobre que dá para favoritar/baixar. Em notebook com tela de toque, `(hover:none)` não dispara.
- Correção: deixar o coração a 55% de opacidade sempre visível (`opacity:.55`), mantendo os demais no hover. Considerar `@media (any-hover:none)` em vez de `(hover:none)`.

**[Médio] Alvos de toque abaixo de 44px**
- O quê: botão "⋯" da linha 30×30 (`app.css:365`, herdado em `:1157`), `.pl-del` 30px, `.search-clear` 24px, `.modal-head button` 32px, `.q-op` 28×22 (36×32 em touch), slider com 8px de altura em touch (`:1231`).
- Por quê: o "⋯" fica colado na borda direita da linha inteira clicável; erro = tocar a música em vez do menu. O slider de 8px dificulta o "arrastar para avançar".
- Correção: em `(pointer:coarse)`: `.t-actions button,.pl-del,.search-clear,.modal-head button{min-width:44px;min-height:44px}` (usar `::after` com `inset:-8px` se o visual precisar ficar pequeno), e `input[type=range]{height:24px; background-clip:content-box}` ou padding vertical na área clicável.

**[Médio] Painel: links "copiar" são `<div onclick>`**
- O quê: `.u-link` (`painel_ui.py:61,68`) não é botão, sem `tabindex`/`role`; ao copiar, a URL é substituída por "Link copiado ✓" e só volta recarregando; `navigator.clipboard` sem tratamento de falha.
- Correção: trocar por `<button type="button" class="u-link">`, manter a URL visível e mostrar "✓ Copiado" ao lado por 1.5s; capturar `.catch` com "Não foi possível copiar; selecione o link".

**[Baixo] Ajustes de polimento** (resumo)
- Botão "Alternar visual (Alt+T)" e botão de layout só como ícone; `Alt+1..4` ajuda só no tooltip.
- `autofocus` na busca (`index.html:111`) pode abrir o teclado ao entrar no celular; usar só em `(pointer:fine)`.
- Chip "Online" abre `/painel` só no PC do host (`app.js:3342`), comportamento invisível. Deixar só a ação "ver offline".
- `100vw` em `app.css:1163` pode gerar rolagem horizontal; usar `100%`.
- Elipse em títulos (`white-space:nowrap`, 26 pontos) corta nomes longos em PT-BR; adicionar `title` com o texto completo nas linhas.
- Painel: `.btn-sm` com 11.5px e `.u-link-type` 11px; subir para 12–13px.

## Plano
**Fazer agora (barato e alto impacto):**
1. Foco visível em busca, inputs e sliders (achado 2, ~10 linhas de CSS).
2. Confirmação do "Renovar QR" no painel (reaproveita `_pCfm`).
3. Cabeçalho mobile com Dispositivos + status de rede (achado 1).
4. Mensagens de erro em PT-BR amigável + "Tentar de novo".

**Fazer depois:**
- Coração e dica de "abrir player" no mini-player; alvos 44px em `(pointer:coarse)`; fonte mínima 12px; coração sempre visível no desktop; links do painel como botões.

**Deixar em paz:**
- Estrutura de abas/biblioteca no celular (Explorar/Biblioteca/Ajustes) — é clara e compacta.
- Paleta e contraste de texto nos 3 temas — medido e adequado.
- Modais, skeletons, estados vazios e skip-link — já fazem o trabalho.
- Os 3 layouts (compact/classic/studio): são escolha de produto; nada indica problema.

## Cobertura
| Lente | Resultado |
| --- | --- |
| Percurso das tarefas | 6 percursos andados; 2 travas relevantes |
| Contraste | Texto: 6.6:1 (`--dim`), 7.8:1 (`--txt-muted`), 5.3–5.7:1 (acento), 5.3:1 (botão primário), 5.7:1 (perigo). Borda de foco ≈ 2:1 (estimado) |
| Teclado/foco | Falha em 4 pontos (achado 2) |
| Alvos de toque | Barra inferior ok (≥ 44px); botões de linha/modal abaixo |
| Estados (vazio/erro/loading) | Vazio e loading bons; erro sem ação |
| Semântica | Bom: `nav aria-label`, `role=dialog`, `aria-pressed` nos toggles. `.u-link` do painel sem papel |

## Não consegui verificar
- Nada foi visto renderizado (nem 375px, nem desktop); layouts "classic/studio" e tema Aurora (acento dinâmico `rgb(var(--cover-tint))`, contraste varia com a capa) só foram lidos.
- Leitores de tela, comportamento real do teclado virtual, e se os toasts de erro ficam tempo suficiente (`toast()` em `app.js:397` não foi lido a fundo).
- Fluxo real de QR → login → instalar PWA em iOS/Android.
- Se `#now` realmente abre a tela cheia ao toque em todos os layouts (visto só em `app.js:2327`).

Posso aplicar os 4 itens de "Fazer agora" nos arquivos, com mudanças mínimas, e validar em 375px e desktop no navegador.
