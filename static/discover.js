// StremMusic — Módulo Podcasts & Rádios Ao Vivo (inspirado no OpenTune)
let _podQuery = '', _podSpeed = 1.0, _podLastSave = 0;
const POD_SPEEDS = [1.0, 1.25, 1.5, 1.75, 2.0];
try {
  const sp = parseFloat(localStorage.getItem('sm-pod-speed') || '1');
  if (POD_SPEEDS.includes(sp)) _podSpeed = sp;
} catch {}

let _radioQuery = '', _radioCountry = 'BR';

function applyPodcastControlsUI(track) {
  const isPod = !!(track && (track.isPodcast || track.kind === 'episode'));
  const isLive = !!(track && track.isLiveRadio);
  document.body.dataset.playerLayout = isLive ? 'radio' : (isPod ? 'podcast' : 'music');
  document.body.classList.toggle('podcast-mode', isPod);
  document.body.classList.toggle('live-radio', isLive);
  document.querySelectorAll('.pod-only-btn').forEach(el => { el.hidden = !isPod; });
  document.querySelectorAll('.music-only-btn').forEach(el => { el.hidden = isPod || isLive; });
  const spBtn = $('#btn-speed');
  if (spBtn) spBtn.textContent = `${_podSpeed}x`;
  if (audio) {
    try { audio.playbackRate = isPod ? _podSpeed : 1.0; } catch {}
  }
  if (isLive) {
    $('#tot-time').textContent = 'AO VIVO';
  }
}

function cyclePodcastSpeed() {
  const i = POD_SPEEDS.indexOf(_podSpeed);
  _podSpeed = POD_SPEEDS[(i + 1) % POD_SPEEDS.length];
  try { localStorage.setItem('sm-pod-speed', String(_podSpeed)); } catch {}
  const spBtn = $('#btn-speed');
  if (spBtn) spBtn.textContent = `${_podSpeed}x`;
  if (audio && document.body.classList.contains('podcast-mode')) {
    try { audio.playbackRate = _podSpeed; } catch {}
  }
  toast(`Velocidade: ${_podSpeed}x`);
}

function skipPodcastSeconds(delta) {
  if (!audio || !isFinite(audio.currentTime)) return;
  const dur = isFinite(audio.duration) ? audio.duration : 0;
  const next = Math.max(0, dur ? Math.min(dur - 0.5, audio.currentTime + delta) : audio.currentTime + delta);
  audio.currentTime = next;
  savePodcastProgress(true);
}

function savePodcastProgress(force, completedFlag) {
  const t = queue[qIndex];
  if (!t || !(t.isPodcast || t.kind === 'episode') || !t.videoId) return;
  const now = Date.now();
  if (!force && now - _podLastSave < 10000) return;
  _podLastSave = now;
  const pos = isFinite(audio.currentTime) ? audio.currentTime : 0;
  const dur = isFinite(audio.duration) ? audio.duration : 0;
  if (!force && pos < 3) return;
  fetch(`/api/podcasts/progress/${encodeURIComponent(t.videoId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      title: t.title || '',
      artist: t.artist || '',
      thumbnail: t.thumbnail || '',
      position: pos,
      duration: dur,
      completed: !!completedFlag,
    }),
  }).catch(() => {});
}

if ($('#btn-speed')) $('#btn-speed').onclick = cyclePodcastSpeed;
if ($('#btn-skip-back')) $('#btn-skip-back').onclick = () => skipPodcastSeconds(-15);
if ($('#btn-skip-fwd')) $('#btn-skip-fwd').onclick = () => skipPodcastSeconds(30);

async function renderPodcastsTab() {
  const [subs, prog] = await Promise.all([
    api('/api/podcasts/subs').catch(() => []),
    api('/api/podcasts/progress').catch(() => []),
  ]);
  const inProg = (prog || []).filter(p => !p.completed && p.position > 5);
  const doneMap = new Map((prog || []).map(p => [p.videoId, p]));

  let html = `
    <div class="sect-header">
      <div><div class="sect-sub">Programas &amp; Episódios</div><div class="sect-title">Podcasts</div></div>
    </div>
    <div class="pl-create">
      <input id="pod-q" value="${esc(_podQuery)}" placeholder="Buscar podcasts ou episódios (ex.: Flow, Nerdcast, Ciência)…">
      <button class="btn" id="pod-go">Buscar</button>
    </div>
    <div id="pod-results"></div>`;

  if (inProg.length) {
    html += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title">Continuar ouvindo</div></div>
      <div class="media-grid">` + inProg.slice(0, 8).map((ep, i) => {
      const pct = ep.duration > 0 ? Math.min(100, Math.round((ep.position / ep.duration) * 100)) : 0;
      return `<div class="media-card" data-pod-prog="${i}">
        <div class="media-card-art">
          <img src="${esc(ep.thumbnail || thumbUrl(ep))}" alt="" loading="lazy" onerror="fixImg(this)">
          <div class="media-card-play">${svgIcon(ICON.play)}</div>
        </div>
        <div class="media-card-title">${esc(ep.title || ep.videoId)}</div>
        <div class="media-card-sub">${esc(ep.artist || '')} · ${fmtTime(ep.position)}</div>
        <div class="pod-prog-bar"><i style="width:${pct}%"></i></div>
      </div>`;
    }).join('') + `</div></div>`;
  }

  if (subs.length) {
    html += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title">Suas inscrições</div></div>
      <div class="pl-grid">` + subs.map(s => `
      <div class="pl-card" data-pod-show="${esc(s.browse_id)}">
        <button class="pl-del" title="Cancelar inscrição" aria-label="Cancelar inscrição em ${esc(s.title || 'podcast')}" data-pod-unsub="${esc(s.browse_id)}">${svgIcon(ICON.trash)}</button>
        <div class="pl-cover">
          ${s.thumbnail ? `<img class="pl-cover-img" src="${esc(s.thumbnail)}" alt="" loading="lazy">` : svgIcon(ICON.note)}
        </div>
        <div class="pl-title">${esc(s.title || 'Podcast')}</div>
        <div class="pl-meta">${esc(s.author || '')}</div>
      </div>`).join('') + `</div></div>`;
  } else {
    html += `<div class="state" style="min-height:200px"><div class="state-icon">${svgIcon(ICON.radio)}</div><h3>Descubra podcasts</h3><p>Busque programas acima para ver todos os episódios, salvar inscrições e continuar de onde parou.</p></div>`;
  }

  list.innerHTML = html;

  const runSearch = async () => {
    const q = ($('#pod-q')?.value || '').trim();
    _podQuery = q;
    if (!q) return;
    const box = $('#pod-results');
    if (!box) return;
    box.innerHTML = skeletonList(5);
    try {
      const d = await api('/api/podcasts/search?q=' + encodeURIComponent(q));
      let out = '';
      if (d.shows?.length) {
        out += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title">Programas</div></div><div class="pl-grid">`
          + d.shows.map(s => `<div class="pl-card" data-pod-show="${esc(s.browseId)}">
            <div class="pl-cover">${s.thumbnail ? `<img class="pl-cover-img" src="${esc(s.thumbnail)}" alt="" loading="lazy">` : svgIcon(ICON.note)}</div>
            <div class="pl-title">${esc(s.title)}</div>
            <div class="pl-meta">${esc(s.author || 'Podcast')}</div>
          </div>`).join('') + `</div></div>`;
      }
      if (d.episodes?.length) {
        out += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title">Episódios</div></div>`
          + d.episodes.map((ep, i) => {
            const p = doneMap.get(ep.videoId);
            const tag = p?.completed ? '<span class="pod-done-tag">Concluído ✓</span>' : (p?.position > 5 ? `<span class="pod-done-tag">${fmtTime(p.position)}</span>` : '');
            return `<div class="track pod-ep-row" data-pod-ep="${i}">
              <div class="t-num"><span class="num">${i + 1}</span>${svgIcon(ICON.play)}</div>
              <img src="${esc(ep.thumbnail || '')}" alt="" loading="lazy">
              <div class="t-info"><div class="t-title">${esc(ep.title)} ${tag}</div><div class="t-artist">${esc(ep.artist || '')}${ep.date ? ' · ' + esc(ep.date) : ''}</div></div>
              <div class="t-dur">${esc(ep.duration || '')}</div>
              <div></div>
            </div>`;
          }).join('') + `</div>`;
      }
      if (!out) out = `<div class="hint">Nenhum podcast encontrado para "${esc(q)}".</div>`;
      box.innerHTML = out;
      box.querySelectorAll('[data-pod-show]').forEach(el => el.onclick = () => openPodcastShow(el.dataset.podShow));
      box.querySelectorAll('[data-pod-ep]').forEach(el => {
        el.onclick = () => {
          const ep = d.episodes[+el.dataset.podEp];
          if (!ep) return;
          const saved = doneMap.get(ep.videoId);
          const item = { ...ep, isPodcast: true, resumePosition: (saved && !saved.completed) ? saved.position : 0 };
          queue = d.episodes.map(x => ({ ...x, isPodcast: true }));
          play(item);
        };
      });
    } catch (e) { box.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  };

  if ($('#pod-go')) $('#pod-go').onclick = runSearch;
  if ($('#pod-q')) $('#pod-q').onkeydown = e => { if (e.key === 'Enter') runSearch(); };
  if (_podQuery) runSearch();

  list.querySelectorAll('[data-pod-prog]').forEach(el => {
    el.onclick = () => {
      const ep = inProg[+el.dataset.podProg];
      if (!ep) return;
      const item = { ...ep, isPodcast: true, resumePosition: ep.position || 0 };
      queue = [item];
      play(item);
    };
  });
  list.querySelectorAll('[data-pod-show]').forEach(el => {
    el.onclick = e => {
      if (e.target.closest('[data-pod-unsub]')) return;
      openPodcastShow(el.dataset.podShow);
    };
  });
  list.querySelectorAll('[data-pod-unsub]').forEach(b => {
    b.onclick = async e => {
      e.stopPropagation();
      await api('/api/podcasts/subs/' + encodeURIComponent(b.dataset.podUnsub), { method: 'DELETE' }).catch(() => {});
      toast('Inscrição removida');
      renderPodcastsTab();
    };
  });
}

async function openPodcastShow(browseId) {
  list.innerHTML = skeletonList(7);
  try {
    const [show, subs, prog] = await Promise.all([
      api('/api/podcasts/show/' + encodeURIComponent(browseId)),
      api('/api/podcasts/subs').catch(() => []),
      api('/api/podcasts/progress').catch(() => []),
    ]);
    const isSub = (subs || []).some(s => s.browse_id === browseId);
    const progMap = new Map((prog || []).map(p => [p.videoId, p]));
    const eps = show.episodes || [];

    list.innerHTML = `
      <div class="pl-hero">
        <div class="pl-hero-cover">${show.thumbnail ? `<img class="pl-cover-img" src="${esc(show.thumbnail)}" alt="">` : ''}</div>
        <div class="pl-hero-info">
          <div class="sect-sub">Podcast · ${esc(show.author || '')}</div>
          <div class="sect-title">${esc(show.title)}</div>
          <div class="pl-actions">
            <button class="btn" id="pod-play-latest">${svgIcon(ICON.play)} Ouvir mais recente</button>
            <button class="btn ${isSub ? 'ghost' : 'accent'}" id="pod-sub-btn">${isSub ? 'Inscrito ✓' : '+ Seguir podcast'}</button>
            <button class="btn ghost" id="pod-back">${svgIcon(ICON.arrowLeft)} Voltar</button>
          </div>
        </div>
      </div>
      <div class="track-list">
        ${eps.map((ep, i) => {
          const p = progMap.get(ep.videoId);
          const badge = p?.completed ? '<span class="pod-done-tag">Concluído ✓</span>'
            : (p?.position > 5 ? `<span class="pod-done-tag">Parou em ${fmtTime(p.position)}</span>` : '');
          return `<div class="track" data-show-ep="${i}">
            <div class="t-num"><span class="num">${i + 1}</span>${svgIcon(ICON.play)}</div>
            <img src="${esc(ep.thumbnail || '')}" alt="" loading="lazy">
            <div class="t-info"><div class="t-title">${esc(ep.title)} ${badge}</div><div class="t-artist">${esc(ep.date || ep.artist || '')}</div></div>
            <div class="t-dur">${esc(ep.duration || '')}</div>
            <div></div>
          </div>`;
        }).join('')}
      </div>`;

    if ($('#pod-back')) $('#pod-back').onclick = () => renderPodcastsTab();
    if ($('#pod-play-latest') && eps.length) {
      $('#pod-play-latest').onclick = () => {
        const p = progMap.get(eps[0].videoId);
        queue = eps.slice();
        play({ ...eps[0], isPodcast: true, resumePosition: (p && !p.completed) ? p.position : 0 });
      };
    }
    const subBtn = $('#pod-sub-btn');
    if (subBtn) {
      let subscribed = isSub;
      subBtn.onclick = async () => {
        if (subscribed) {
          await api('/api/podcasts/subs/' + encodeURIComponent(browseId), { method: 'DELETE' });
          subscribed = false; subBtn.textContent = '+ Seguir podcast'; subBtn.className = 'btn accent';
          toast('Inscrição removida');
        } else {
          await api('/api/podcasts/subs', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ browseId, title: show.title, author: show.author, thumbnail: show.thumbnail }),
          });
          subscribed = true; subBtn.textContent = 'Inscrito ✓'; subBtn.className = 'btn ghost';
          toast('Seguindo podcast');
        }
      };
    }
    list.querySelectorAll('[data-show-ep]').forEach(el => {
      el.onclick = () => {
        const ep = eps[+el.dataset.showEp];
        if (!ep) return;
        const p = progMap.get(ep.videoId);
        queue = eps.slice();
        play({ ...ep, isPodcast: true, resumePosition: (p && !p.completed) ? p.position : 0 });
      };
    });
  } catch (e) { showError(e, 'Falha ao abrir podcast'); }
}

async function renderRadiosTab() {
  const favs = await api('/api/radios/favs').catch(() => []);
  const favSet = new Set((favs || []).map(x => x.stationuuid));
  const genres = ['mpb', 'sertanejo', 'rock', 'pop', 'jazz', 'lofi', 'electronic', 'news'];

  let html = `
    <div class="sect-header">
      <div><div class="sect-sub">Radio Browser · +50 mil estações FM/Web</div><div class="sect-title">Rádios Ao Vivo</div></div>
    </div>
    <div class="pl-create">
      <input id="rad-q" value="${esc(_radioQuery)}" placeholder="Buscar rádio por nome (ex.: Jovem Pan, Antena 1, Kiss FM)…">
      <select class="set-select" id="rad-country" aria-label="País">
        <option value="BR" ${_radioCountry === 'BR' ? 'selected' : ''}>Brasil</option>
        <option value="US" ${_radioCountry === 'US' ? 'selected' : ''}>EUA</option>
        <option value="PT" ${_radioCountry === 'PT' ? 'selected' : ''}>Portugal</option>
        <option value="ALL" ${_radioCountry === 'ALL' ? 'selected' : ''}>Mundo</option>
      </select>
      <button class="btn" id="rad-go">Buscar</button>
    </div>
    <div class="mood-ribbon">
      ${genres.map(g => `<button type="button" class="mood-chip" data-rtag="${esc(g)}">${esc(g.toUpperCase())}</button>`).join('')}
    </div>`;

  if (favs.length) {
    html += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title">Rádios Favoritas</div></div>
      <div id="rad-fav-list">${renderRadioRows(favs, favSet)}</div></div>`;
  }
  html += `<div class="home-sect"><div class="home-sect-head"><div class="home-sect-title" id="rad-res-title">Populares agora</div></div>
      <div id="rad-results">${skeletonList(6)}</div></div>`;

  list.innerHTML = html;

  const loadStations = async (tag = '') => {
    const q = ($('#rad-q')?.value || '').trim();
    const c = $('#rad-country')?.value || 'BR';
    _radioQuery = q; _radioCountry = c;
    const box = $('#rad-results'), ttl = $('#rad-res-title');
    if (!box) return;
    if (ttl) ttl.textContent = tag ? `Gênero: ${tag.toUpperCase()}` : (q ? `Resultados para "${q}"` : 'Populares agora');
    box.innerHTML = skeletonList(5);
    try {
      const stations = await api(`/api/radios/search?q=${encodeURIComponent(q)}&country=${encodeURIComponent(c)}&tag=${encodeURIComponent(tag)}`);
      box.innerHTML = stations.length
        ? renderRadioRows(stations, favSet)
        : `<div class="hint">Nenhuma estação encontrada.</div>`;
      bindRadioRows(box, stations, favSet);
    } catch (e) { box.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  };

  if ($('#rad-fav-list')) bindRadioRows($('#rad-fav-list'), favs, favSet);
  if ($('#rad-go')) $('#rad-go').onclick = () => loadStations('');
  if ($('#rad-q')) $('#rad-q').onkeydown = e => { if (e.key === 'Enter') loadStations(''); };
  if ($('#rad-country')) $('#rad-country').onchange = () => loadStations('');
  list.querySelectorAll('[data-rtag]').forEach(b => b.onclick = () => loadStations(b.dataset.rtag));
  loadStations('');
}

function renderRadioRows(stations, favSet) {
  return stations.map((st, i) => {
    const isFav = favSet.has(st.stationuuid);
    const meta = [st.country, st.codec, st.bitrate ? `${st.bitrate}k` : '', st.tags].filter(Boolean).join(' · ');
    return `<div class="dl-row rad-row" data-rad-i="${i}">
      ${st.favicon ? `<img src="${esc(st.favicon)}" alt="" style="width:40px;height:40px;border-radius:8px;object-fit:cover;background:var(--bg-elevated)" onerror="this.style.display='none'">` : `<div class="dl-icon">${svgIcon(ICON.radio)}</div>`}
      <div class="dl-info">
        <div class="dl-name">${esc(st.name)} <span class="live-pill">AO VIVO</span></div>
        <div class="dl-sub">${esc(meta)}</div>
      </div>
      <button type="button" class="pc-btn rad-fav-btn ${isFav ? 'active' : ''}" data-rfav="${esc(st.stationuuid)}" title="${isFav ? 'Remover rádio dos favoritos' : 'Favoritar rádio'}" aria-label="${isFav ? 'Remover rádio ' + esc(st.name) + ' dos favoritos' : 'Favoritar rádio ' + esc(st.name)}" aria-pressed="${isFav ? 'true' : 'false'}">${svgIcon(isFav ? ICON.heartFill : ICON.heart)}</button>
      <button type="button" class="dl-play" data-rplay="${i}">${svgIcon(ICON.play)} Ouvir</button>
    </div>`;
  }).join('');
}

function bindRadioRows(container, stations, favSet) {
  container.querySelectorAll('[data-rplay]').forEach(b => {
    b.onclick = () => {
      const st = stations[+b.dataset.rplay];
      if (!st) return;
      const track = {
        videoId: 'rad_' + st.stationuuid,
        title: st.name,
        artist: `Rádio Ao Vivo${st.country ? ' · ' + st.country : ''}`,
        thumbnail: st.favicon || '',
        streamUrl: st.streamUrl,
        isLiveRadio: true,
      };
      queue = [track];
      play(track);
    };
  });
  container.querySelectorAll('[data-rfav]').forEach(b => {
    b.onclick = async e => {
      e.stopPropagation();
      const suid = b.dataset.rfav;
      const st = stations.find(x => x.stationuuid === suid);
      if (!st) return;
      if (favSet.has(suid)) {
        await api('/api/radios/favs/' + encodeURIComponent(suid), { method: 'DELETE' }).catch(() => {});
        favSet.delete(suid);
        toast('Rádio removida das favoritas');
      } else {
        await api('/api/radios/favs', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(st),
        }).catch(() => {});
        favSet.add(suid);
        toast('Rádio salva nas favoritas');
      }
      renderRadiosTab();
    };
  });
}
