// StremMusic — Módulo WebSocket Remote (PC ↔ Celular) & Progresso ao Vivo
let _wsConn = null, _wsRetryMs = 1500, _wsRetryTimer = null;
let _wsSelfId = '', _wsDevices = [], _wsActiveDeviceId = '';
let _wsSelectedTargetId = '', _wsRemoteStates = {};
let _remSeeking = false;

function detectDeviceName() {
  const ua = navigator.userAgent || '';
  const standalone = window.matchMedia?.('(display-mode: standalone)').matches || typeof window.StremApp !== 'undefined';
  let base = 'Navegador';
  if (/Android/i.test(ua)) base = 'Android';
  else if (/iPhone/i.test(ua)) base = 'iPhone';
  else if (/iPad/i.test(ua)) base = 'iPad';
  else if (/Windows/i.test(ua)) base = 'PC Windows';
  else if (/Macintosh|Mac OS/i.test(ua)) base = 'Mac';
  else if (/Linux/i.test(ua)) base = 'PC Linux';
  return standalone ? `${base} (App)` : base;
}

function buildLocalWsState() {
  const t = queue[qIndex] || null;
  return {
    type: 'state',
    track: (t && t.videoId) ? {
      videoId: t.videoId,
      title: t.title || '',
      artist: t.artist || '',
      thumbnail: t.thumbnail || '',
      duration: t.duration || '',
      local: !!(t.local || String(t.videoId).startsWith('up_')),
    } : null,
    paused: !!(audio.paused || !currentId),
    currentTime: isFinite(audio.currentTime) ? audio.currentTime : 0,
    duration: isFinite(audio.duration) ? audio.duration : 0,
    volume: userVol,
    shuffle: isShuffle,
    repeatMode,
    queueLen: queue.length,
  };
}

function emitWsState() {
  if (!_wsConn || _wsConn.readyState !== WebSocket.OPEN) return;
  try { _wsConn.send(JSON.stringify(buildLocalWsState())); } catch {}
}

function sendRemoteCmd(action, value) {
  if (!_wsConn || _wsConn.readyState !== WebSocket.OPEN) {
    toast('Sem conexão em tempo real no momento.');
    return;
  }
  const targetId = getEffectiveRemoteTargetId();
  if (!targetId || targetId === _wsSelfId) return;
  try {
    _wsConn.send(JSON.stringify({ type: 'cmd', targetId, action, value }));
  } catch {}
}

function getEffectiveRemoteTargetId() {
  const peers = _wsDevices.filter(d => d.id !== _wsSelfId);
  if (!peers.length) return '';
  if (_wsSelectedTargetId && peers.some(d => d.id === _wsSelectedTargetId)) return _wsSelectedTargetId;
  if (_wsActiveDeviceId && _wsActiveDeviceId !== _wsSelfId && peers.some(d => d.id === _wsActiveDeviceId)) return _wsActiveDeviceId;
  const playingPeer = peers.find(d => !d.paused && d.track);
  return (playingPeer || peers[0]).id;
}

function handleRemoteCmd(msg) {
  const act = msg.action;
  const val = msg.value;
  if (act === 'toggle') {
    if (currentId) $('#play-btn').click();
    else if (queue.length) play(queue[Math.max(0, qIndex)]);
  } else if (act === 'play') {
    if (!audio.src && queue[Math.max(0, qIndex)]) play(queue[Math.max(0, qIndex)]);
    else if (audio.paused) { initAudioGraph(); resumeAudioCtx(); setDeckFade(audio, 1); audio.play().catch(() => {}); }
  } else if (act === 'pause') {
    if (!audio.paused) { cancelCrossfade(); audio.pause(); }
  } else if (act === 'next') {
    $('#btn-next').click();
  } else if (act === 'prev') {
    $('#btn-prev').click();
  } else if (act === 'seek') {
    const s = parseFloat(val);
    if (isFinite(s) && isFinite(audio.duration) && audio.duration > 0) {
      audio.currentTime = Math.max(0, Math.min(audio.duration, s));
    }
  } else if (act === 'volume') {
    const v = parseFloat(val);
    if (isFinite(v)) setVol(v);
  } else if (act === 'playTrack' && val && val.videoId) {
    if (!queue.some(x => x.videoId === val.videoId)) queue = queue.concat([val]);
    play(val);
  }
  setTimeout(emitWsState, 80);
}

function updateRemoteBadgeAndModal() {
  const peers = _wsDevices.filter(d => d.id !== _wsSelfId);
  const btn = $('#btn-remote'), badge = $('#remote-badge');
  if (btn) btn.classList.toggle('has-peers', peers.length > 0);
  if (badge) {
    if (peers.length > 0) {
      badge.classList.add('on');
      badge.textContent = String(peers.length);
    } else {
      badge.classList.remove('on');
      badge.textContent = '';
    }
  }

  const modal = $('#remote-modal');
  if (!modal || !modal.classList.contains('open')) return;

  const selfBar = $('#remote-self');
  if (selfBar) {
    const connected = _wsConn && _wsConn.readyState === WebSocket.OPEN;
    selfBar.textContent = connected
      ? `Conectado como "${detectDeviceName()}" · ${peers.length ? `${peers.length} outro(s) aparelho(s) neste perfil` : 'abra o StremMusic no PC ou celular com o mesmo perfil para controlar remotamente'}`
      : 'Reconectando ao canal de tempo real…';
  }

  const devBox = $('#remote-devices');
  const targetId = getEffectiveRemoteTargetId();
  if (devBox) {
    devBox.innerHTML = _wsDevices.map(d => {
      const isSelf = d.id === _wsSelfId;
      const isSel = !isSelf && d.id === targetId;
      const sub = d.track?.title
        ? `${d.paused ? '⏸' : '▶'} ${d.track.title}${d.track.artist ? ' · ' + d.track.artist : ''}`
        : 'Parado';
      const pill = isSelf ? '<span class="remote-pill">Este aparelho</span>'
        : (!d.paused && d.track ? '<span class="remote-pill live">Tocando</span>' : '<span class="remote-pill">Online</span>');
      return `<div class="remote-dev ${isSelf ? 'self' : ''} ${isSel ? 'selected' : ''}" data-rem-dev="${esc(d.id)}">
        <div style="min-width:0">
          <div class="remote-dev-name">${esc(d.name)}</div>
          <div class="remote-dev-sub">${esc(sub)}</div>
        </div>
        ${pill}
      </div>`;
    }).join('');
    devBox.querySelectorAll('.remote-dev[data-rem-dev]:not(.self)').forEach(el => {
      el.onclick = () => {
        _wsSelectedTargetId = el.dataset.remDev;
        updateRemoteBadgeAndModal();
      };
    });
  }

  const card = $('#remote-card');
  if (!card) return;
  if (!targetId) {
    card.style.display = 'none';
    return;
  }
  const targetDev = _wsDevices.find(d => d.id === targetId);
  const st = _wsRemoteStates[targetId] || (targetDev ? { track: targetDev.track, paused: targetDev.paused, currentTime: 0, duration: 0, volume: 0.8 } : null);
  card.style.display = '';
  $('#rem-target-label').textContent = `Controlando: ${targetDev ? targetDev.name : 'Outro dispositivo'}`;
  const tr = st?.track;
  $('#rem-title').textContent = tr?.title || 'Nenhuma faixa ativa';
  $('#rem-artist').textContent = tr?.artist || 'Escolha ou dê play remotamente';
  const rImg = $('#rem-img');
  if (rImg) {
    const tu = tr ? thumbUrl(tr) : '';
    if (tu) { rImg.src = tu; rImg.style.visibility = 'visible'; }
    else { rImg.removeAttribute('src'); rImg.style.visibility = 'hidden'; }
  }
  const remPlaying = Boolean(st && !st.paused);
  $('#rem-play-i').innerHTML = remPlaying ? ICON.pause.d : ICON.play.d;
  $('#rem-play')?.setAttribute('aria-label', remPlaying ? 'Pausar no dispositivo remoto' : 'Reproduzir no dispositivo remoto');
  if (!_remSeeking) {
    const dur = st?.duration || 0, cur = st?.currentTime || 0;
    $('#rem-cur').textContent = fmtTime(cur);
    $('#rem-tot').textContent = fmtTime(dur);
    const rSeek = $('#rem-seek');
    if (rSeek) {
      rSeek.value = dur > 0 ? Math.min(1000, Math.round((cur / dur) * 1000)) : 0;
      paintRange(rSeek);
    }
  }
  const rVol = $('#rem-vol');
  if (rVol && st?.volume != null) {
    rVol.value = st.volume;
    paintRange(rVol);
  }
}

function openRemoteModal() {
  if (typeof openModalEl === 'function') openModalEl('#remote-modal');
  else $('#remote-modal')?.classList.add('open');
  updateRemoteBadgeAndModal();
}
function closeRemoteModal() {
  if (typeof closeModalEl === 'function') closeModalEl('#remote-modal');
  else $('#remote-modal')?.classList.remove('open');
}

function initWsRemote() {
  if ($('#btn-remote')) $('#btn-remote').onclick = openRemoteModal;
  if ($('#remote-close')) $('#remote-close').onclick = closeRemoteModal;
  if ($('#remote-modal')) $('#remote-modal').onclick = e => { if (e.target.id === 'remote-modal') closeRemoteModal(); };

  if ($('#rem-play')) $('#rem-play').onclick = () => sendRemoteCmd('toggle');
  if ($('#rem-prev')) $('#rem-prev').onclick = () => sendRemoteCmd('prev');
  if ($('#rem-next')) $('#rem-next').onclick = () => sendRemoteCmd('next');
  const rSeek = $('#rem-seek');
  if (rSeek) {
    rSeek.addEventListener('input', () => {
      _remSeeking = true;
      paintRange(rSeek);
      const tid = getEffectiveRemoteTargetId();
      const dur = _wsRemoteStates[tid]?.duration || 0;
      if (dur > 0) $('#rem-cur').textContent = fmtTime((rSeek.value / 1000) * dur);
    });
    rSeek.addEventListener('change', () => {
      const tid = getEffectiveRemoteTargetId();
      const dur = _wsRemoteStates[tid]?.duration || 0;
      _remSeeking = false;
      if (dur > 0) sendRemoteCmd('seek', (rSeek.value / 1000) * dur);
    });
  }
  const rVol = $('#rem-vol');
  if (rVol) {
    rVol.addEventListener('input', () => {
      paintRange(rVol);
      sendRemoteCmd('volume', parseFloat(rVol.value));
    });
  }
  const rTake = $('#rem-takeover');
  if (rTake) {
    rTake.onclick = () => {
      const tid = getEffectiveRemoteTargetId();
      const st = _wsRemoteStates[tid] || _wsDevices.find(d => d.id === tid);
      const tr = st?.track;
      if (!tr || !tr.videoId) { toast('Nenhuma música ativa no outro dispositivo.'); return; }
      sendRemoteCmd('pause');
      if (!queue.some(x => x.videoId === tr.videoId)) queue = queue.concat([tr]);
      if (st.currentTime > 3) pendingSeek = st.currentTime;
      play(tr);
      closeRemoteModal();
      toast('Reprodução transferida para este aparelho');
    };
  }

  onDeck('play', () => { emitWsState(); emitLtSync(); });
  onDeck('pause', () => { emitWsState(); emitLtSync(); });
  onDeck('loadedmetadata', () => { emitWsState(); emitLtSync(); });
  onDeck('volumechange', emitWsState);
  setInterval(() => { if (!audio.paused && currentId) { emitWsState(); emitLtSync(); } }, 4000);

  if ($('#lt-create')) $('#lt-create').onclick = () => {
    if (_wsConn?.readyState === WebSocket.OPEN) _wsConn.send(JSON.stringify({ type: 'lt_create' }));
    else toast('Conectando ao servidor em tempo real…');
  };
  if ($('#lt-join')) $('#lt-join').onclick = () => {
    const c = ($('#lt-code-inp')?.value || '').trim().toUpperCase();
    if (!c) { toast('Digite o código da sala'); return; }
    if (_wsConn?.readyState === WebSocket.OPEN) _wsConn.send(JSON.stringify({ type: 'lt_join', code: c }));
  };
  if ($('#lt-leave')) $('#lt-leave').onclick = () => {
    if (_wsConn?.readyState === WebSocket.OPEN) _wsConn.send(JSON.stringify({ type: 'lt_leave' }));
  };
  const sendChat = () => {
    const inp = $('#lt-chat-inp');
    const txt = (inp?.value || '').trim();
    if (!txt || !_wsConn || _wsConn.readyState !== WebSocket.OPEN) return;
    _wsConn.send(JSON.stringify({ type: 'lt_chat', text: txt }));
    inp.value = '';
  };
  if ($('#lt-chat-send')) $('#lt-chat-send').onclick = sendChat;
  if ($('#lt-chat-inp')) $('#lt-chat-inp').onkeydown = e => { if (e.key === 'Enter') sendChat(); };

  connectWs();
}

let _ltRoom = null;
function emitLtSync() {
  if (!_ltRoom || _ltRoom.hostId !== _wsSelfId) return;
  if (!_wsConn || _wsConn.readyState !== WebSocket.OPEN) return;
  const st = buildLocalWsState();
  st.type = 'lt_sync';
  try { _wsConn.send(JSON.stringify(st)); } catch {}
}

function renderLtUI() {
  const lobby = $('#lt-lobby'), active = $('#lt-active'), badge = $('#lt-badge');
  if (!lobby || !active) return;
  if (!_ltRoom) {
    lobby.style.display = '';
    active.style.display = 'none';
    if (badge) badge.textContent = '';
    return;
  }
  lobby.style.display = 'none';
  active.style.display = '';
  const isHost = _ltRoom.hostId === _wsSelfId;
  if (badge) badge.textContent = isHost ? 'Host' : 'Ouvinte';
  if ($('#lt-room-code')) $('#lt-room-code').textContent = _ltRoom.code || '';
  const mem = $('#lt-members');
  if (mem) {
    mem.innerHTML = (_ltRoom.members || []).map(m =>
      `<span class="remote-pill ${m.isHost ? 'live' : ''}">${esc(m.name)}${m.isHost ? ' (Host)' : ''}</span>`
    ).join('');
  }
}

function applyLtState(st) {
  if (!_ltRoom || _ltRoom.hostId === _wsSelfId || !st || !st.track?.videoId) return;
  const tr = st.track;
  if (currentId !== tr.videoId) {
    if (!queue.some(x => x.videoId === tr.videoId)) queue = queue.concat([tr]);
    if (st.currentTime > 2) pendingSeek = st.currentTime;
    play(tr);
    return;
  }
  if (!st.paused && audio.paused) audio.play().catch(() => {});
  else if (st.paused && !audio.paused) audio.pause();
  if (isFinite(st.currentTime) && Math.abs((audio.currentTime || 0) - st.currentTime) > 3.5) {
    try { audio.currentTime = st.currentTime; } catch {}
  }
}

function connectWs() {
  if (_wsRetryTimer) { clearTimeout(_wsRetryTimer); _wsRetryTimer = null; }
  if (navigator.onLine === false) {
    _wsRetryTimer = setTimeout(connectWs, 5000);
    return;
  }
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let sk = '';
  try { sk = localStorage.getItem('sm-sk') || ''; } catch {}
  const qs = sk ? `?sk=${encodeURIComponent(sk)}` : '';
  let sock;
  try {
    sock = new WebSocket(`${proto}//${location.host}/ws${qs}`);
  } catch {
    _wsRetryTimer = setTimeout(connectWs, 5000);
    return;
  }
  _wsConn = sock;

  sock.onopen = () => {
    _wsRetryMs = 1500;
    try {
      sock.send(JSON.stringify({ type: 'hello', deviceName: detectDeviceName(), canPlay: true }));
    } catch {}
    if (currentId) emitWsState();
    updateRemoteBadgeAndModal();
  };

  sock.onmessage = ev => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (!msg || typeof msg !== 'object') return;
    if (msg.type === 'welcome') {
      _wsSelfId = msg.clientId || '';
      _wsDevices = Array.isArray(msg.devices) ? msg.devices : [];
      _wsActiveDeviceId = msg.activeDeviceId || '';
      if (msg.activeState?.deviceId) _wsRemoteStates[msg.activeState.deviceId] = msg.activeState;
      updateRemoteBadgeAndModal();
    } else if (msg.type === 'devices') {
      _wsDevices = Array.isArray(msg.devices) ? msg.devices : [];
      _wsActiveDeviceId = msg.activeDeviceId || '';
      if (msg.activeState?.deviceId) _wsRemoteStates[msg.activeState.deviceId] = msg.activeState;
      updateRemoteBadgeAndModal();
    } else if (msg.type === 'state' && msg.state?.deviceId) {
      _wsRemoteStates[msg.state.deviceId] = msg.state;
      if (msg.activeDeviceId) _wsActiveDeviceId = msg.activeDeviceId;
      const d = _wsDevices.find(x => x.id === msg.state.deviceId);
      if (d) { d.paused = msg.state.paused; d.track = msg.state.track; }
      updateRemoteBadgeAndModal();
    } else if (msg.type === 'cmd') {
      handleRemoteCmd(msg);
    } else if (msg.type === 'job_progress' && msg.job?.id) {
      const fn = _wsJobListeners.get(msg.job.id);
      if (fn) fn(msg.job);
    } else if (msg.type === 'lt_room') {
      _ltRoom = msg.room || null;
      renderLtUI();
      if (_ltRoom?.state) applyLtState(_ltRoom.state);
    } else if (msg.type === 'lt_state' && msg.state) {
      applyLtState(msg.state);
    } else if (msg.type === 'lt_chat') {
      const log = $('#lt-chat-log');
      if (log) {
        const line = document.createElement('div');
        line.className = 'lt-chat-line';
        line.innerHTML = `<b>${esc(msg.fromName || 'Amigo')}:</b> ${esc(msg.text || '')}`;
        log.appendChild(line);
        log.scrollTop = log.scrollHeight;
      }
    } else if (msg.type === 'lt_error' && msg.error) {
      toast(msg.error);
    }
  };

  sock.onclose = ev => {
    if (_wsConn === sock) _wsConn = null;
    updateRemoteBadgeAndModal();
    if (ev.code === 4403) return;
    _wsRetryTimer = setTimeout(connectWs, _wsRetryMs);
    _wsRetryMs = Math.min(15000, Math.round(_wsRetryMs * 1.7));
  };
}
