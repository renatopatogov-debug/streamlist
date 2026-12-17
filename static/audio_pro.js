// StremMusic — Módulo Audio Pro (Equalizador 5 bandas, Normalizador, Crossfade A/B, Sleep Timer & Resumo)
const EQ_BANDS = [
  { freq: 60,    label: '60 Hz',   type: 'lowshelf' },
  { freq: 230,   label: '230 Hz',  type: 'peaking' },
  { freq: 910,   label: '910 Hz',  type: 'peaking' },
  { freq: 3600,  label: '3.6 kHz', type: 'peaking' },
  { freq: 14000, label: '14 kHz',  type: 'highshelf' },
];
const EQ_PRESETS = {
  flat:  [0, 0, 0, 0, 0],
  bass:  [6, 4, 0, 0, 1],
  pop:   [-1, 2.5, 4, 2, -1],
  rock:  [4.5, 2, -2, 2.5, 4.5],
  vocal: [-2, 1, 4.5, 3, 0],
};

let _audioCtx = null, _deckGainA = null, _deckGainB = null;
let _eqNodes = [], _compNode = null, _normBypass = null, _normMakeup = null;
let _eqPreset = 'flat', _eqGains = [0, 0, 0, 0, 0], _normEnabled = false, _crossfadeSec = 0;

(function loadAudioPrefs() {
  try {
    const p = localStorage.getItem('sm-eq-preset');
    if (p && (EQ_PRESETS[p] || p === 'custom')) _eqPreset = p;
    const g = JSON.parse(localStorage.getItem('sm-eq-gains') || 'null');
    if (Array.isArray(g) && g.length === 5) {
      _eqGains = g.map(v => Math.max(-12, Math.min(12, parseFloat(v) || 0)));
    } else if (EQ_PRESETS[_eqPreset]) {
      _eqGains = EQ_PRESETS[_eqPreset].slice();
    }
    _normEnabled = localStorage.getItem('sm-norm') === '1';
    const xf = parseInt(localStorage.getItem('sm-crossfade') || '0', 10);
    _crossfadeSec = isNaN(xf) ? 0 : Math.max(0, Math.min(8, xf));
  } catch {}
})();

function updateEqBtnIndicator() {
  const b = $('#btn-eq');
  if (!b) return;
  const active = _normEnabled || _crossfadeSec > 0 || _eqGains.some(v => Math.abs(v) > 0.05);
  b.classList.toggle('active', active);
}
updateEqBtnIndicator();

function isAudioDspNeeded() {
  const iosXfade = /iPad|iPhone|iPod/.test(navigator.userAgent || '') && _crossfadeSec > 0;
  return _normEnabled || iosXfade || _eqGains.some(v => Math.abs(v) > 0.05);
}

function initAudioGraph(force) {
  if (_audioCtx) return;
  if (!force && !isAudioDspNeeded()) return;
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return;
  try {
    _audioCtx = new Ctx();
    const srcA = _audioCtx.createMediaElementSource(audioA);
    _deckGainA = _audioCtx.createGain();
    srcA.connect(_deckGainA);

    if (audioB) {
      const srcB = _audioCtx.createMediaElementSource(audioB);
      _deckGainB = _audioCtx.createGain();
      srcB.connect(_deckGainB);
    }

    _eqNodes = EQ_BANDS.map((b, i) => {
      const f = _audioCtx.createBiquadFilter();
      f.type = b.type;
      f.frequency.value = b.freq;
      if (b.type === 'peaking') f.Q.value = 1.0;
      f.gain.value = _eqGains[i] || 0;
      return f;
    });

    _deckGainA.connect(_eqNodes[0]);
    if (_deckGainB) _deckGainB.connect(_eqNodes[0]);
    for (let i = 0; i < _eqNodes.length - 1; i++) _eqNodes[i].connect(_eqNodes[i + 1]);

    const lastEq = _eqNodes[_eqNodes.length - 1];
    _normBypass = _audioCtx.createGain();
    _compNode = _audioCtx.createDynamicsCompressor();
    _compNode.threshold.value = -24;
    _compNode.knee.value = 30;
    _compNode.ratio.value = 4;
    _compNode.attack.value = 0.005;
    _compNode.release.value = 0.25;
    _normMakeup = _audioCtx.createGain();

    lastEq.connect(_normBypass);
    _normBypass.connect(_audioCtx.destination);
    lastEq.connect(_compNode);
    _compNode.connect(_normMakeup);
    _normMakeup.connect(_audioCtx.destination);

    applyNormRouting(true);
  } catch (err) {
    console.warn('Web Audio API indisponível, mantendo saída direta:', err);
    _audioCtx = null;
  }
}

function resumeAudioCtx() {
  if (_audioCtx && _audioCtx.state === 'suspended') {
    _audioCtx.resume().catch(() => {});
  }
}

function applyEqGains() {
  if (!_audioCtx && _eqGains.some(v => Math.abs(v) > 0.05)) {
    initAudioGraph(true);
    resumeAudioCtx();
  }
  if (_eqNodes.length === 5 && _audioCtx) {
    const now = _audioCtx.currentTime;
    _eqNodes.forEach((n, i) => {
      const v = _eqGains[i] || 0;
      try { n.gain.setTargetAtTime(v, now, 0.02); } catch { n.gain.value = v; }
    });
  }
  try {
    localStorage.setItem('sm-eq-preset', _eqPreset);
    localStorage.setItem('sm-eq-gains', JSON.stringify(_eqGains));
  } catch {}
  updateEqBtnIndicator();
}

function applyNormRouting(immediate) {
  if (_audioCtx && _normBypass && _normMakeup) {
    const now = _audioCtx.currentTime;
    const byp = _normEnabled ? 0 : 1;
    const mk = _normEnabled ? 1.35 : 0;
    if (immediate) {
      _normBypass.gain.value = byp;
      _normMakeup.gain.value = mk;
    } else {
      _normBypass.gain.setTargetAtTime(byp, now, 0.03);
      _normMakeup.gain.setTargetAtTime(mk, now, 0.03);
    }
  }
  try { localStorage.setItem('sm-norm', _normEnabled ? '1' : '0'); } catch {}
  updateEqBtnIndicator();
}

function setDeckFade(el, factor) {
  if (!el) return;
  const f = Math.max(0, Math.min(1, factor));
  const gNode = (el === audioA) ? _deckGainA : _deckGainB;
  if (_audioCtx && gNode) {
    gNode.gain.value = f;
    el.volume = userVol;
  } else {
    el.volume = Math.max(0, Math.min(1, userVol * f));
  }
}

function renderEqModal() {
  const bandsEl = $('#eq-bands');
  if (!bandsEl) return;
  bandsEl.innerHTML = EQ_BANDS.map((b, i) => {
    const val = _eqGains[i] || 0;
    const sign = val > 0 ? '+' : '';
    return `<div class="eq-band-row">
      <span class="eq-band-freq">${b.label}</span>
      <input type="range" class="eq-slider" data-band="${i}" min="-12" max="12" step="0.5" value="${val}" aria-label="Banda ${b.label}">
      <span class="eq-band-db" id="eq-db-${i}">${sign}${val.toFixed(1)} dB</span>
    </div>`;
  }).join('');

  bandsEl.querySelectorAll('.eq-slider').forEach(sl => {
    paintRange(sl);
    sl.oninput = () => {
      const idx = +sl.dataset.band;
      const v = parseFloat(sl.value) || 0;
      _eqGains[idx] = v;
      _eqPreset = 'custom';
      paintRange(sl);
      const dbEl = $('#eq-db-' + idx);
      if (dbEl) dbEl.textContent = `${v > 0 ? '+' : ''}${v.toFixed(1)} dB`;
      document.querySelectorAll('.eq-preset').forEach(p => p.classList.toggle('on', p.dataset.preset === _eqPreset));
      applyEqGains();
    };
  });

  document.querySelectorAll('.eq-preset').forEach(btn => {
    btn.classList.toggle('on', btn.dataset.preset === _eqPreset);
    btn.onclick = () => {
      const p = btn.dataset.preset;
      if (!EQ_PRESETS[p]) return;
      _eqPreset = p;
      _eqGains = EQ_PRESETS[p].slice();
      applyEqGains();
      renderEqModal();
    };
  });

  const normChk = $('#eq-norm');
  if (normChk) {
    normChk.checked = _normEnabled;
    normChk.onchange = () => {
      _normEnabled = !!normChk.checked;
      if (_normEnabled) initAudioGraph(true);
      resumeAudioCtx();
      applyNormRouting(false);
    };
  }

  const xfInp = $('#eq-xfade'), xfVal = $('#eq-xfade-val');
  if (xfInp && xfVal) {
    xfInp.value = String(_crossfadeSec);
    paintRange(xfInp);
    xfVal.textContent = _crossfadeSec > 0 ? `${_crossfadeSec} s` : 'Desligado';
    xfInp.oninput = () => {
      _crossfadeSec = Math.max(0, Math.min(8, parseInt(xfInp.value, 10) || 0));
      paintRange(xfInp);
      xfVal.textContent = _crossfadeSec > 0 ? `${_crossfadeSec} s` : 'Desligado';
      try { localStorage.setItem('sm-crossfade', String(_crossfadeSec)); } catch {}
      updateEqBtnIndicator();
    };
  }
}

function openEqModal() {
  renderEqModal();
  if (typeof openModalEl === 'function') openModalEl('#eq-modal');
  else $('#eq-modal')?.classList.add('open');
}
function closeEqModal() {
  if (typeof closeModalEl === 'function') closeModalEl('#eq-modal');
  else $('#eq-modal')?.classList.remove('open');
}
if ($('#btn-eq')) $('#btn-eq').onclick = openEqModal;
if ($('#eq-close')) $('#eq-close').onclick = closeEqModal;
if ($('#eq-modal')) $('#eq-modal').onclick = e => { if (e.target.id === 'eq-modal') closeEqModal(); };

// --- Crossfade A/B ---
let _xfadeActive = false, _xfadeTimer = null, _xfadeTriedFor = '';

function cancelCrossfade() {
  if (_xfadeTimer) { clearInterval(_xfadeTimer); _xfadeTimer = null; }
  _xfadeActive = false;
  const idle = (audio === audioA) ? audioB : audioA;
  if (idle && !idle.paused) {
    try { idle.pause(); idle.removeAttribute('src'); idle.load(); } catch {}
  }
  setDeckFade(audioA, 1);
  setDeckFade(audioB, 1);
}

async function startCrossfadeTo(nxt, ni, durSec) {
  if (_xfadeActive || !audioB || !nxt?.videoId) return;
  _xfadeActive = true;
  _xfadeTriedFor = currentId || '';
  const startToken = playToken;
  const outEl = audio;
  const inEl = (audio === audioA) ? audioB : audioA;

  const isLocal = nxt.local || (nxt.videoId || '').startsWith('up_');
  let src = isLocal ? `/api/local/${nxt.videoId}` : `/api/stream/${nxt.videoId}`;
  let isOff = false;
  if (!isLocal) {
    try {
      const rec = await Offline.get(nxt.videoId);
      if (startToken !== playToken) { _xfadeActive = false; return; }
      if (rec && rec.blob && rec.blob.size > 0) {
        if (_blobUrl) URL.revokeObjectURL(_blobUrl);
        _blobUrl = URL.createObjectURL(rec.blob);
        src = _blobUrl;
        isOff = true;
      }
    } catch {}
  }
  if (startToken !== playToken) { _xfadeActive = false; return; }

  initAudioGraph();
  resumeAudioCtx();
  setDeckFade(inEl, 0);
  inEl.muted = outEl.muted;
  inEl.volume = userVol;
  inEl.src = src;
  inEl.load();

  try {
    await inEl.play();
  } catch {
    _xfadeActive = false;
    setDeckFade(inEl, 1);
    return;
  }
  if (startToken !== playToken) {
    try { inEl.pause(); } catch {}
    _xfadeActive = false;
    return;
  }

  const xToken = ++playToken;
  audio = inEl;
  currentId = nxt.videoId;
  qIndex = ni;
  streamTries = 0;
  setOfflineBadge(isOff);
  setNowPlaying(nxt);
  setBusy(false);
  updatePrevNext();
  $('#play-i').innerHTML = ICON.pause.d;
  document.body.classList.add('is-playing');
  if (!nxt.local) {
    fetch(`/api/history/${nxt.videoId}?title=${encodeURIComponent(nxt.title || '')}&artist=${encodeURIComponent(nxt.artist || '')}&thumbnail=${encodeURIComponent(nxt.thumbnail || '')}`, { method: 'POST' }).catch(() => {});
  }
  clearTimeout(resolveTimer);
  resolveTimer = setTimeout(() => {
    if (xToken !== playToken) return;
    const after = queue[qIndex + 1];
    if (after?.videoId && after.videoId !== lastResolvedId) {
      lastResolvedId = after.videoId;
      fetch(`/api/resolve/${after.videoId}?title=${encodeURIComponent(after.title || '')}&artist=${encodeURIComponent(after.artist || '')}`).catch(() => {});
    }
    lyrPrefetch(nxt);
  }, 1400);

  const fadeMs = Math.max(600, durSec * 1000);
  const t0 = Date.now();
  _xfadeTimer = setInterval(() => {
    const p = Math.min(1, (Date.now() - t0) / fadeMs);
    // Curva Equal-Power (cos/sin): evita queda de volume no meio da transição
    const outGain = Math.cos(p * Math.PI * 0.5);
    const inGain = Math.sin(p * Math.PI * 0.5);
    setDeckFade(outEl, outGain);
    setDeckFade(inEl, inGain);
    if (p >= 1) {
      clearInterval(_xfadeTimer);
      _xfadeTimer = null;
      _xfadeActive = false;
      try { outEl.pause(); outEl.removeAttribute('src'); outEl.load(); } catch {}
      setDeckFade(outEl, 1);
      setDeckFade(inEl, 1);
    }
  }, 50);
}

// --- Sleep Timer ---
let _sleepMode = 0; // 0 | 15 | 30 | 45 | 60 | 'eot'
let _sleepEndAt = 0, _sleepTick = null, _sleepFading = false;

function updateSleepUI() {
  const btn = $('#btn-sleep'), badge = $('#sleep-badge'), st = $('#sleep-status');
  const active = !!_sleepMode;
  if (btn) btn.classList.toggle('active', active);
  if (badge) {
    if (!_sleepMode) {
      badge.classList.remove('on');
      badge.textContent = '';
    } else if (_sleepMode === 'eot') {
      badge.classList.add('on');
      badge.textContent = 'Fim';
    } else {
      const remMin = Math.max(1, Math.ceil((_sleepEndAt - Date.now()) / 60000));
      badge.classList.add('on');
      badge.textContent = `${remMin}m`;
    }
  }
  if (st) {
    if (!_sleepMode) st.textContent = 'Desligado — escolha em quanto tempo pausar a reprodução.';
    else if (_sleepMode === 'eot') st.textContent = 'Ativo — a reprodução vai parar suavemente no fim desta faixa.';
    else {
      const remSec = Math.max(0, Math.ceil((_sleepEndAt - Date.now()) / 1000));
      st.textContent = `Ativo — pausando em ${fmtTime(remSec)}.`;
    }
  }
  document.querySelectorAll('.sleep-opt').forEach(b => {
    b.classList.toggle('on', String(b.dataset.sleep) === String(_sleepMode));
  });
}

function clearSleepTimer(notify) {
  _sleepMode = 0;
  _sleepEndAt = 0;
  _sleepFading = false;
  if (_sleepTick) { clearInterval(_sleepTick); _sleepTick = null; }
  updateSleepUI();
  if (notify) toast('Sleep Timer desligado');
}

function triggerSleepFadeAndPause() {
  if (_sleepFading) return;
  _sleepFading = true;
  cancelCrossfade();
  if (audio.paused) {
    clearSleepTimer(false);
    setDeckFade(audio, 1);
    return;
  }
  const t0 = Date.now(), dur = 1500;
  const iv = setInterval(() => {
    const p = Math.min(1, (Date.now() - t0) / dur);
    setDeckFade(audio, 1 - p);
    if (p >= 1) {
      clearInterval(iv);
      audio.pause();
      setDeckFade(audio, 1);
      clearSleepTimer(false);
      toast('Sleep Timer: reprodução pausada');
    }
  }, 60);
}

function setSleepTimer(val) {
  if (_sleepTick) { clearInterval(_sleepTick); _sleepTick = null; }
  _sleepFading = false;
  setDeckFade(audio, 1);
  if (!val || val === '0') {
    clearSleepTimer(true);
    return;
  }
  if (val === 'eot') {
    _sleepMode = 'eot';
    _sleepEndAt = 0;
    updateSleepUI();
    toast('Sleep Timer: pausa no fim desta faixa');
    return;
  }
  const mins = parseInt(val, 10) || 0;
  _sleepMode = mins;
  _sleepEndAt = Date.now() + mins * 60000;
  updateSleepUI();
  toast(`Sleep Timer: ${mins} min`);
  _sleepTick = setInterval(() => {
    if (!_sleepMode || _sleepMode === 'eot') return;
    if (Date.now() >= _sleepEndAt) {
      clearInterval(_sleepTick);
      _sleepTick = null;
      triggerSleepFadeAndPause();
    } else {
      updateSleepUI();
    }
  }, 1000);
}

function openSleepModal() {
  updateSleepUI();
  if (typeof openModalEl === 'function') openModalEl('#sleep-modal');
  else $('#sleep-modal')?.classList.add('open');
}
function closeSleepModal() {
  if (typeof closeModalEl === 'function') closeModalEl('#sleep-modal');
  else $('#sleep-modal')?.classList.remove('open');
}
if ($('#btn-sleep')) $('#btn-sleep').onclick = openSleepModal;
if ($('#sleep-close')) $('#sleep-close').onclick = closeSleepModal;
if ($('#sleep-modal')) $('#sleep-modal').onclick = e => { if (e.target.id === 'sleep-modal') closeSleepModal(); };
document.querySelectorAll('.sleep-opt').forEach(b => {
  b.onclick = () => { setSleepTimer(b.dataset.sleep); closeSleepModal(); };
});

function maybeCrossfadeOrSleepTick() {
  if (!isFinite(audio.duration) || audio.duration <= 0 || audio.paused || isSeeking) return;
  const rem = audio.duration - audio.currentTime;
  if (_sleepMode === 'eot') {
    if (audio.duration > 5 && rem > 0 && rem <= 1.6 && !_sleepFading) {
      _sleepFading = true;
      const t0 = Date.now(), dur = Math.max(400, rem * 1000);
      const iv = setInterval(() => {
        if (_sleepMode !== 'eot' || audio.paused) { clearInterval(iv); setDeckFade(audio, 1); return; }
        const p = Math.min(1, (Date.now() - t0) / dur);
        setDeckFade(audio, 1 - p);
        if (p >= 1) clearInterval(iv);
      }, 60);
    }
    return;
  }
  if (_crossfadeSec > 0 && repeatMode !== 2 && !_xfadeActive && audio.duration > Math.max(15, _crossfadeSec * 2 + 2)) {
    if (rem > 0.3 && rem <= _crossfadeSec && _xfadeTriedFor !== currentId) {
      const ni = nextIndex(1);
      const nxt = (ni >= 0) ? queue[ni] : null;
      if (nxt && nxt.videoId && nxt.videoId !== currentId) {
        startCrossfadeTo(nxt, ni, Math.min(_crossfadeSec, rem));
      }
    }
  }
}

// --- Estatísticas Locais (Card Resumo) ---
function renderStatsCard(stats) {
  if (!stats || !stats.unique_tracks) return '';
  const topT = (stats.top_tracks || []).slice(0, 5);
  const topA = (stats.top_artists || []).slice(0, 5);
  return `<div class="stats-card" id="stats-card">
    <div class="stats-head">
      <div class="stats-title">Seu Resumo no Perfil</div>
      <div class="stats-kpis">
        <span class="stats-kpi"><b>${stats.total_plays || 0}</b> reproduções</span>
        <span class="stats-kpi"><b>${stats.unique_tracks || 0}</b> músicas</span>
        <span class="stats-kpi"><b>${stats.unique_artists || 0}</b> artistas</span>
        <span class="stats-kpi"><b>${stats.favorites_count || 0}</b> favoritas</span>
      </div>
    </div>
    <div class="stats-cols">
      <div>
        <div class="stats-col-title">Top Músicas</div>
        ${topT.map((t, i) => `<div class="stats-item" data-stat-vid="${esc(t.videoId)}">
          <span class="stats-rank">${i + 1}</span>
          <img src="${esc(thumbUrl(t))}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
          <div class="stats-meta">
            <div class="stats-name">${esc(t.title || t.videoId)}</div>
            <div class="stats-sub">${esc(t.artist || '')}</div>
          </div>
          <span class="stats-count">${t.plays || 1}×</span>
        </div>`).join('')}
      </div>
      <div>
        <div class="stats-col-title">Top Artistas</div>
        ${topA.length ? topA.map((a, i) => `<div class="stats-item" data-stat-artist="${esc(a.artist)}">
          <span class="stats-rank">${i + 1}</span>
          <img src="${esc(a.thumbnail || '')}" alt="" loading="lazy" ${a.thumbnail ? `onerror="this.style.visibility='hidden'"` : 'style="visibility:hidden"'}>
          <div class="stats-meta">
            <div class="stats-name">${esc(a.artist)}</div>
            <div class="stats-sub">${a.tracks || 1} faixa${a.tracks !== 1 ? 's' : ''}</div>
          </div>
          <span class="stats-count">${a.plays || 1}×</span>
        </div>`).join('') : '<div class="stats-sub" style="padding:6px 0">Ouça mais artistas para compor o ranking.</div>'}
      </div>
    </div>
  </div>`;
}

function bindStatsCard(stats) {
  if (!stats) return;
  const card = $('#stats-card');
  if (!card) return;
  const topT = stats.top_tracks || [];
  card.querySelectorAll('[data-stat-vid]').forEach(el => {
    el.onclick = () => {
      const t = topT.find(x => x.videoId === el.dataset.statVid);
      if (!t) return;
      if (!queue.some(x => x.videoId === t.videoId)) queue = queue.concat([t]);
      play(t);
    };
  });
  card.querySelectorAll('[data-stat-artist]').forEach(el => {
    el.onclick = () => {
      const q = el.dataset.statArtist || '';
      if (!q) return;
      $('#search').value = q;
      nav('search');
    };
  });
}
