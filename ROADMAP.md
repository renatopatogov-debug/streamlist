# Roadmap & Ideias Futuras — StremMusic

Registro de melhorias planejadas e referências técnicas para próximas versões.

## 1. Ideias aproveitadas do ClashFLAC (`ajisth69/ClashFLAC`)
- [ ] **Auto-tagging completo nos downloads:** embutir capa em alta resolução, tags (artista, álbum, ano, faixa, ISRC) e letra sincronizada (LRCLIB) diretamente no arquivo baixado (via `mutagen` / `ffmpeg`), aproveitando `metadata_service.py` e `lyrics_service.py`.
- [ ] **Matching inteligente por ISRC:** usar ISRC ao importar links/playlists externas (ex.: Spotify → YouTube Music) para localizar a versão oficial de estúdio com mais precisão e evitar covers/clipes.
- [ ] **Fonte Hi-Res/FLAC opcional no `/painel`:** opção avançada para usuários que configurarem credenciais/tokens próprios (ex.: Tidal/Qobuz), mantendo YouTube/Opus como padrão leve para 4G/5G e cache.
