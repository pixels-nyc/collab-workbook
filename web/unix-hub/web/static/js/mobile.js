window.__logs = [];
const originalLog = console.log;
console.log = (...args) => {
  window.__logs.push({type: 'log', text: args.join(' ')});
  originalLog.apply(console, args);
};
const originalWarn = console.warn;
console.warn = (...args) => {
  window.__logs.push({type: 'warn', text: args.join(' ')});
  originalWarn.apply(console, args);
};
const originalError = console.error;
console.error = (...args) => {
  window.__logs.push({type: 'error', text: args.join(' ')});
  originalError.apply(console, args);
};

const SERVER = window.location.origin;
let pc = null, stream = null, peerId = null, analyser = null, rafId = null, telemetryChannel = null, isSpeaking = false, gateThreshold = parseFloat(localStorage.getItem('gateThreshold') || '2.0');
let audioCtx = null, gainNode = null, sourceNode = null, destNode = null;
let isPaused = false;
let isHolding = false;
let isLocked = false;
let wakeLock = null;

async function requestWakeLock() {
  try {
    if ('wakeLock' in navigator) {
      wakeLock = await navigator.wakeLock.request('screen');
      console.log('Screen Wake Lock active');
    }
  } catch (err) {
    console.warn('Wake Lock failed:', err.message);
  }
}

function releaseWakeLock() {
  if (wakeLock) {
    wakeLock.release().then(() => wakeLock = null);
  }
}
  
function setStatus(text, state) {
  document.getElementById('status-label').textContent = text;
  const dot = document.getElementById('dot');
  dot.className = 'status-dot' + (state ? ' ' + state : '');
}
  
// ── List input devices ────────────────────────────────────────────────────────
async function refreshMics() {
  const sel = document.getElementById('mic-select');
  const cur = sel.value;
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const mics = devices.filter(d => d.kind === 'audioinput');
    
    sel.innerHTML = mics.map(m => 
      `<option value="${m.deviceId}"${m.deviceId === cur ? ' selected' : ''}>${m.label || 'Microphone ' + m.deviceId.slice(0, 5) + '…'}</option>`
    ).join('');
    
    if (mics.length === 0) {
      sel.innerHTML = '<option value="">Default microphone</option>';
    }
  } catch (e) {
    console.warn('Could not enumerate microphones:', e);
  }
}
  
// ── Audio level meter ────────────────────────────────────────────────────────
function startMeter() {
  if (!analyser) return;
  const data = new Uint8Array(analyser.frequencyBinCount);
  const meter = document.getElementById('meter');
  function tick() {
    if (!analyser) return;
    analyser.getByteFrequencyData(data);
    const avg = data.reduce((a, b) => a + b, 0) / data.length;
    const widthPercent = Math.min(100, avg * 2.5);
    meter.style.width = widthPercent + '%';
    
    // Dynamic glows scaling with amplitude
    if (widthPercent > 0) {
      let shadowColor = 'rgba(74, 222, 128, 0.4)'; // green
      if (widthPercent > 80) {
        shadowColor = 'rgba(248, 113, 113, 0.8)'; // red
      } else if (widthPercent > 50) {
        shadowColor = 'rgba(251, 191, 36, 0.7)'; // yellow/orange
      }
      const glowRadius = Math.min(20, 4 + widthPercent / 5);
      meter.style.boxShadow = `0 0 ${glowRadius}px ${shadowColor}`;
    } else {
      meter.style.boxShadow = 'none';
    }
    
    // Voice activity detection
    const isNowSpeaking = (avg > gateThreshold);
    if (isNowSpeaking !== isSpeaking) {
      isSpeaking = isNowSpeaking;
      if (telemetryChannel && telemetryChannel.readyState === 'open') {
        try {
          telemetryChannel.send(JSON.stringify({ event: 'speaking', speaking: isSpeaking }));
        } catch (e) {}
      }
    }
    
    rafId = requestAnimationFrame(tick);
  }
  tick();
}
  
// ── Audio level control state ────────────────────────────────────────────────
function updateAudioFeedState() {
  const shouldTransmit = !isPaused && (isHolding || isLocked);
  
  if (stream) {
    stream.getAudioTracks().forEach(t => {
      t.enabled = shouldTransmit;
    });
  }
  
  const btnTalk = document.getElementById('btn-talk');
  const btnLock = document.getElementById('btn-lock');
  const btnPause = document.getElementById('btn-pause');
  
  if (isHolding) {
    btnTalk.classList.add('holding');
    btnTalk.textContent = '🔊 Active Transmission';
  } else {
    btnTalk.classList.remove('holding');
    btnTalk.textContent = '🎙️ Hold to Talk';
  }
  
  if (isLocked) {
    btnLock.classList.add('locked');
    btnLock.textContent = '🔒 Mic Locked ON';
  } else {
    btnLock.classList.remove('locked');
    btnLock.textContent = '🔓 Mic Unlocked (Hold to Talk)';
  }
  
  if (isPaused) {
    btnPause.textContent = '▶ Resume Audio';
    btnPause.classList.remove('warning');
    btnPause.classList.add('paused');
  } else {
    btnPause.textContent = '⏸ Pause Audio';
    btnPause.classList.remove('paused');
    btnPause.classList.add('warning');
  }
  
  let sink = document.getElementById('sink-select').value;
  const suffix = document.getElementById('device-suffix').value.trim().toLowerCase().replace(/[^a-z0-9_]/g, '');
  if (suffix) {
    const base = sink.split('_')[0];
    sink = `${base}_${suffix}`;
  }
  
  if (isPaused) {
    setStatus('Paused (Streaming → ' + sink + ')', 'warn');
  } else if (shouldTransmit) {
    setStatus('Streaming → ' + sink, 'on');
  } else {
    setStatus('Muted (Streaming → ' + sink + ')', 'warn');
  }
}

function showConnectedUI() {
  document.getElementById('btn-disconnect').style.display = '';
  document.getElementById('btn-pause').style.display = '';
  document.getElementById('talk-controls').style.display = 'flex';
  
  // Show PiP trigger banner if PiP is supported
  if (document.pictureInPictureEnabled || (document.createElement('video').requestPictureInPicture)) {
    document.getElementById('pip-prompt').style.display = 'flex';
  }
  
  updateAudioFeedState();
}

function stopMeter() {
  if (rafId) cancelAnimationFrame(rafId);
  const meter = document.getElementById('meter');
  if (meter) {
    meter.style.width = '0%';
    meter.style.boxShadow = 'none';
  }
}
  
// ── WebRTC connect ────────────────────────────────────────────────────────────
async function connect() {
  // Start PiP keep-alive immediately to preserve user gesture
  if (document.pictureInPictureEnabled || (document.createElement('video').requestPictureInPicture)) {
    try {
      startPipStream();
    } catch (pipErr) {
      console.warn("Failed to auto-start PiP:", pipErr);
    }
  }
  
  // Request wake lock
  await requestWakeLock();

  let sink = document.getElementById('sink-select').value;
  const suffix = document.getElementById('device-suffix').value.trim().toLowerCase().replace(/[^a-z0-9_]/g, '');
  if (suffix) {
    const base = sink.split('_')[0];
    sink = `${base}_${suffix}`;
  }
  const micId = document.getElementById('mic-select').value;
  document.getElementById('btn-connect').disabled = true;
  setStatus('Requesting microphone…', '');
  
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    const origin = window.location.origin;
    setStatus('🔒 Secure context required. Open ' + origin.replace('http://','https://') + ' first.', 'err');
    document.getElementById('btn-connect').disabled = false;
    stopPipStream();
    releaseWakeLock();
    return;
  }
  
  const constraints = {
    audio: micId ? {
      deviceId: { exact: micId },
      autoGainControl: false,
      noiseSuppression: true,
      echoCancellation: false,
      latency: 0
    } : {
      autoGainControl: false,
      noiseSuppression: true,
      echoCancellation: false,
      latency: 0
    },
    video: false
  };
  
  try {
    stream = await navigator.mediaDevices.getUserMedia(constraints);
  } catch(e) {
    setStatus('Mic access denied: ' + e.message, 'err');
    document.getElementById('btn-connect').disabled = false;
    stopPipStream();
    releaseWakeLock();
    return;
  }
  
  await refreshMics();
  
  try {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    sourceNode = audioCtx.createMediaStreamSource(stream);
    gainNode = audioCtx.createGain();
    
    const gainSliderVal = document.getElementById('gain-slider').value;
    const gainVal = getGainValue(gainSliderVal);
    gainNode.gain.value = gainVal;
    
    destNode = audioCtx.createMediaStreamDestination();
    sourceNode.connect(gainNode);
    gainNode.connect(destNode);
    
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = 256;
    gainNode.connect(analyser);
    
    startMeter();
  } catch (err) {
    console.error('Failed to initialize AudioContext:', err);
    analyser = null;
  }
  
  setStatus('Connecting to server…', '');
  
  pc = new RTCPeerConnection({
    iceServers: [
      { urls: 'stun:stun.l.google.com:19302' },
      { urls: 'stun:stun1.l.google.com:19302' }
    ]
  });
  
  telemetryChannel = pc.createDataChannel("telemetry");
  telemetryChannel.onopen = () => {
    console.log("Telemetry Data Channel opened");
  };
  
  const webrtcStream = (destNode && destNode.stream) ? destNode.stream : stream;
  webrtcStream.getAudioTracks().forEach(t => pc.addTrack(t, webrtcStream));
  
  pc.oniceconnectionstatechange = () => {
    const s = pc.iceConnectionState;
    if (s === 'connected' || s === 'completed') {
      setStatus('Connected → ' + sink, 'on');
      document.getElementById('connect-card')?.classList.remove('reconnecting');
      showConnectedUI();
    } else if (s === 'disconnected') {
      setStatus('Reconnecting… (transient drop)', 'warn');
      document.getElementById('connect-card')?.classList.add('reconnecting');
    } else if (s === 'failed' || s === 'closed') {
      setStatus('Disconnected (' + s + ')', 'err');
      document.getElementById('connect-card')?.classList.remove('reconnecting');
    }
  };
  
  const offer = await pc.createOffer({ offerToReceiveAudio: true });
  await pc.setLocalDescription(offer);
  
  await new Promise(r => {
    if (pc.iceGatheringState === 'complete') return r();
    pc.onicegatheringstatechange = () => {
      if (pc.iceGatheringState === 'complete') r();
    };
    setTimeout(r, 3000);
  });
  
  const latencyVal = parseInt(document.getElementById('latency-select').value, 10) || 50;
  const resp = await fetch('/offer', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      sdp:     pc.localDescription.sdp,
      type:    pc.localDescription.type,
      sink:    sink,
      latency: latencyVal
    })
  });
  const data = await resp.json();
  peerId = data.peer_id;
  await pc.setRemoteDescription({ type: data.type, sdp: data.sdp });
  setStatus('Streaming → ' + sink, 'on');
  showConnectedUI();
  refreshPeers();
}
  
async function disconnect() {
  document.getElementById('connect-card')?.classList.remove('reconnecting');
  if (peerId) {
    await fetch('/peer/' + peerId, { method: 'DELETE' }).catch(() => {});
    peerId = null;
  }
  stopMeter();
  if (pc) {
    pc.close();
    pc = null;
  }
  activeMicCardId = null;
  if (typeof updateCardMicVisuals === 'function') updateCardMicVisuals();
  if (stream) { stream.getTracks().forEach(t => t.stop()); stream = null; }
  if (audioCtx) {
    try { audioCtx.close(); } catch(e) {}
    audioCtx = null;
  }
  gainNode = null;
  sourceNode = null;
  destNode = null;
  analyser = null;
  stopMeter();
  
  document.getElementById('pip-prompt').style.display = 'none';
  stopPipStream();

  // Release wake lock
  releaseWakeLock();

  document.getElementById('btn-connect').disabled = false;
  document.getElementById('btn-disconnect').style.display = 'none';
  document.getElementById('btn-pause').style.display = 'none';
  document.getElementById('talk-controls').style.display = 'none';
  
  isPaused = false;
  isHolding = false;
  isLocked = false;
  
  const btnPause = document.getElementById('btn-pause');
  btnPause.textContent = '⏸ Pause Audio';
  btnPause.classList.remove('paused');
  btnPause.classList.add('warning');

  setStatus('Disconnected', '');
  refreshPeers();
}
  
async function togglePause() {
  if (!stream && !isPaused) return;
  isPaused = !isPaused;
  
  if (isPaused) {
    if (stream) {
      stream.getTracks().forEach(t => t.stop());
      stream = null;
    }
    updateAudioFeedState();
  } else {
    const btnPause = document.getElementById('btn-pause');
    btnPause.disabled = true;
    setStatus('Reconnecting mic…', '');
    const micId = document.getElementById('mic-select').value;
    const constraints = {
      audio: micId ? {
        deviceId: { exact: micId },
        autoGainControl: false,
        noiseSuppression: true,
        echoCancellation: false,
        latency: 0
      } : {
        autoGainControl: false,
        noiseSuppression: true,
        echoCancellation: false,
        latency: 0
      },
      video: false
    };
    try {
      stream = await navigator.mediaDevices.getUserMedia(constraints);
      if (sourceNode) sourceNode.disconnect();
      sourceNode = audioCtx.createMediaStreamSource(stream);
      sourceNode.connect(gainNode);
      updateAudioFeedState();
    } catch(e) {
      setStatus('Mic resume failed: ' + e.message, 'err');
      isPaused = true;
      updateAudioFeedState();
    } finally {
      btnPause.disabled = false;
    }
  }
}

function toggleLock() {
  if (!stream) return;
  isLocked = !isLocked;
  updateAudioFeedState();
}

async function refreshPeers() {
  try {
    const r = await fetch('/sinks');
    const d = await r.json();
    const ul = document.getElementById('peers-list');
    const sel = document.getElementById('sink-select');
    if (sel && d.sinks) {
      const cur = sel.value;
      sel.innerHTML = d.sinks.map(s =>
        `<option value="${s}"${s===cur?' selected':''}>${s}</option>`
      ).join('');
    }
    if (ul && d.peers) {
      ul.innerHTML = d.peers.length
        ? d.peers.map(p => `<li><span>🔗 ${p.peer_id}</span><b>${p.sink}</b></li>`).join('')
        : '<li>No active connections</li>';
    }
  } catch(e) {
    const ul = document.getElementById('peers-list');
    if (ul) ul.innerHTML = '<li>Server unreachable</li>';
  }
}

const btnConnectEl = document.getElementById('btn-connect');
if (btnConnectEl) btnConnectEl.onclick = connect;
const btnDisconnectEl = document.getElementById('btn-disconnect');
if (btnDisconnectEl) btnDisconnectEl.onclick = disconnect;
const btnPauseEl = document.getElementById('btn-pause');
if (btnPauseEl) btnPauseEl.onclick = togglePause;
const btnLockEl = document.getElementById('btn-lock');
if (btnLockEl) btnLockEl.onclick = toggleLock;

const btnTalk = document.getElementById('btn-talk');
if (btnTalk) {
  function handleTalkStart(e) {
    if (e) e.preventDefault();
    if (isPaused) return;
    isHolding = true;
    updateAudioFeedState();
  }
  function handleTalkEnd(e) {
    if (e) e.preventDefault();
    isHolding = false;
    updateAudioFeedState();
  }
  btnTalk.addEventListener('touchstart', handleTalkStart);
  btnTalk.addEventListener('touchend', handleTalkEnd);
  btnTalk.addEventListener('touchcancel', handleTalkEnd);
}

function getGainValue(sliderVal) {
  const x = parseFloat(sliderVal);
  return x <= 40 ? Math.pow(x / 40, 2) : 1.0 + 49.0 * Math.pow((x - 40) / 60, 2);
}

const gainSlider = document.getElementById('gain-slider');
if (gainSlider) {
  gainSlider.oninput = (e) => {
    const sliderVal = e.target.value;
    const gainVal = getGainValue(sliderVal);
    const gainValSpan = document.getElementById('gain-val');
    if (gainValSpan) {
      gainValSpan.textContent = (gainVal < 1.0 ? gainVal.toFixed(2) : (gainVal <= 5.0 ? gainVal.toFixed(1) : Math.round(gainVal))) + 'x';
    }
    if (gainNode && !isPaused) gainNode.gain.value = gainVal;
  };
}

// Handle threshold slider input
const thresholdSlider = document.getElementById('threshold-slider');
if (thresholdSlider) {
  thresholdSlider.oninput = (e) => {
    const val = parseFloat(e.target.value);
    gateThreshold = val;
    const threshValSpan = document.getElementById('threshold-val');
    if (threshValSpan) threshValSpan.textContent = val.toFixed(1);
    const marker = document.getElementById('threshold-marker');
    if (marker) {
      marker.style.left = (val * 2.5) + '%';
    }
    localStorage.setItem('gateThreshold', val.toString());
  };
}

// Handle latency profile selection
const latencySelect = document.getElementById('latency-select');
if (latencySelect) {
  latencySelect.onchange = (e) => {
    localStorage.setItem('latencyProfile', e.target.value);
  };
}

// Initialize from localStorage
(function() {
  const savedThreshold = localStorage.getItem('gateThreshold');
  if (savedThreshold !== null) {
    gateThreshold = parseFloat(savedThreshold);
    const slider = document.getElementById('threshold-slider');
    if (slider) slider.value = Math.round(gateThreshold);
    const valSpan = document.getElementById('threshold-val');
    if (valSpan) valSpan.textContent = gateThreshold.toFixed(1);
    const marker = document.getElementById('threshold-marker');
    if (marker) marker.style.left = (gateThreshold * 2.5) + '%';
  }
  const savedLatency = localStorage.getItem('latencyProfile');
  if (savedLatency !== null) {
    const sel = document.getElementById('latency-select');
    if (sel) sel.value = savedLatency;
  }
})();

// ── Mobile Bottom Navigation & Tab Swapping ───────────────────────────────────
const navBtnAudio = document.getElementById('nav-btn-audio');
const navBtnPeers = document.getElementById('nav-btn-peers');
const navBtnWorkspace = document.getElementById('nav-btn-workspace');
const navBtnAgents = document.getElementById('nav-btn-agents');
const navBtnPlugins = document.getElementById('nav-btn-plugins');

const panelAudio = document.getElementById('panel-audio');
const panelPeers = document.getElementById('panel-peers');
const panelWorkspace = document.getElementById('panel-workspace');
const panelAgents = document.getElementById('panel-agents');
const panelPlugins = document.getElementById('panel-plugins');

let sessionWorkspaces = {};
let lastActiveWorkspace = 'default';
let lastActiveSession = 'default';

let terminalInitialized = false;
function activateTab(btn, panel) {
  document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  
  btn.classList.add('active');
  panel.classList.add('active');
  
  const headerControls = document.getElementById('header-workspace-controls');
  if (headerControls) {
    headerControls.style.display = (panel === panelWorkspace) ? 'flex' : 'none';
  }
  if (typeof updateHeaderDeviceAndWorkspace === 'function') {
    updateHeaderDeviceAndWorkspace();
  }
  
  if (panel === panelWorkspace) {
    if (!terminalInitialized) {
      terminalInitialized = true;
      initTerminal();
    } else {
      if (typeof fitAllTerminals === 'function') {
        fitAllTerminals();
      }
    }
  }
  
  if (typeof adjustLayoutForViewport === 'function') {
    adjustLayoutForViewport();
  }
}

function handleTabClick(btn, panel, pathName) {
    try {
      const prefix = window.location.pathname.startsWith('/mobile') ? '/mobile' : '/desktop';
      history.pushState(null, '', prefix + '/' + pathName);
    } catch (e) {
      console.warn("Could not push state (likely running from file://):", e);
    }
    activateTab(btn, panel);
}

if (navBtnAudio) navBtnAudio.onclick = () => handleTabClick(navBtnAudio, panelAudio, 'audio');
if (navBtnPeers) navBtnPeers.onclick = () => handleTabClick(navBtnPeers, panelPeers, 'peers');
if (navBtnWorkspace) navBtnWorkspace.onclick = () => handleTabClick(navBtnWorkspace, panelWorkspace, 'workspace');
if (navBtnAgents) navBtnAgents.onclick = () => handleTabClick(navBtnAgents, panelAgents, 'agents');
if (navBtnPlugins) {
  navBtnPlugins.onclick = () => {
    handleTabClick(navBtnPlugins, panelPlugins, 'plugins');
    fetchPlugins();
  };
}

window.addEventListener('popstate', () => {
    initTabFromUrl();
});

function initTabFromUrl() {
    const path = window.location.pathname;
    if (path.endsWith('/audio')) activateTab(navBtnAudio, panelAudio);
    else if (path.endsWith('/peers')) activateTab(navBtnPeers, panelPeers);
    else if (path.endsWith('/workspace')) activateTab(navBtnWorkspace, panelWorkspace);
    else if (path.endsWith('/agents') && navBtnAgents) activateTab(navBtnAgents, panelAgents);
    else if (path.endsWith('/plugins') && navBtnPlugins) {
        activateTab(navBtnPlugins, panelPlugins);
        fetchPlugins();
    }
    else activateTab(navBtnAudio, panelAudio);
}

// Ensure the correct tab is highlighted on load
document.addEventListener('DOMContentLoaded', initTabFromUrl);

// ── MCP Plugins Logic ─────────────────────────────────────────
async function fetchPlugins() {
  try {
    const nodeSel = document.getElementById('unified-node-select');
    const node = nodeSel ? nodeSel.value : '';
    const res = await fetch(`/api/plugins?node=${encodeURIComponent(node)}`);
    if (res.ok) {
      const data = await res.json();
      renderPlugins(data.plugins);
    } else {
      console.error('Failed to fetch plugins');
    }
  } catch (err) {
    console.error('Error fetching plugins:', err);
  }
}

function renderPlugins(plugins) {
  const container = document.getElementById('plugins-list');
  container.innerHTML = '';
  if (plugins.length === 0) {
    container.innerHTML = '<p style="color: var(--muted); padding: 1rem;">No plugins found.</p>';
    return;
  }
  
  plugins.forEach(p => {
    const card = document.createElement('div');
    card.className = 'card';
    card.style.display = 'flex';
    card.style.flexDirection = 'column';
    card.style.gap = '0.5rem';
    
    const header = document.createElement('div');
    header.style.display = 'flex';
    header.style.justifyContent = 'space-between';
    header.style.alignItems = 'center';
    
    const title = document.createElement('h3');
    title.textContent = p.name;
    title.style.margin = '0';
    title.style.fontSize = '1.1rem';
    
    const controls = document.createElement('div');
    controls.style.display = 'flex';
    controls.style.gap = '0.5rem';
    
    const btnSave = document.createElement('button');
    btnSave.textContent = 'Save';
    btnSave.style.minHeight = 'unset';
    btnSave.style.height = '28px';
    btnSave.style.padding = '0 0.75rem';
    btnSave.style.fontSize = '0.8rem';
    
    const btnDelete = document.createElement('button');
    btnDelete.textContent = 'Delete';
    btnDelete.className = 'danger';
    btnDelete.style.minHeight = 'unset';
    btnDelete.style.height = '28px';
    btnDelete.style.padding = '0 0.75rem';
    btnDelete.style.fontSize = '0.8rem';
    
    controls.appendChild(btnSave);
    controls.appendChild(btnDelete);
    header.appendChild(title);
    header.appendChild(controls);
    
    const editor = document.createElement('textarea');
    editor.style.width = '100%';
    editor.style.height = '150px';
    editor.style.fontFamily = 'monospace';
    editor.style.backgroundColor = '#1a1b26';
    editor.style.color = '#c0caf5';
    editor.style.border = '1px solid #414868';
    editor.style.borderRadius = '4px';
    editor.style.padding = '0.5rem';
    
    if (p.error) {
      editor.value = p.error;
      editor.style.color = '#f7768e';
      editor.readOnly = true;
    } else {
      editor.value = JSON.stringify(p.content, null, 2);
    }
    
    btnSave.onclick = async () => {
      try {
        const contentStr = editor.value;
        const nodeSel = document.getElementById('unified-node-select');
        const node = nodeSel ? nodeSel.value : '';
        const res = await fetch('/api/plugins', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ filename: p.filename, content: contentStr, node: node })
        });
        if (res.ok) {
          fetchPlugins();
        } else {
          const errData = await res.json();
          alert('Save failed: ' + errData.error);
        }
      } catch (err) {
        alert('Save failed: ' + err.message);
      }
    };
    
    btnDelete.onclick = async () => {
      if (confirm(`Delete plugin ${p.filename}?`)) {
        try {
          const nodeSel = document.getElementById('unified-node-select');
          const node = nodeSel ? nodeSel.value : '';
          const res = await fetch(`/api/plugins/${p.filename}?node=${encodeURIComponent(node)}`, { method: 'DELETE' });
          if (res.ok) {
            fetchPlugins();
          } else {
            alert('Delete failed');
          }
        } catch (err) {
          alert('Delete failed: ' + err.message);
        }
      }
    };
    
    card.appendChild(header);
    card.appendChild(editor);
    container.appendChild(card);
  });
}

document.getElementById('btn-new-plugin').onclick = () => {
  const name = prompt('Enter plugin filename (e.g. mcp-server.json):');
  if (name) {
    let filename = name;
    if (!filename.endsWith('.json')) filename += '.json';
    
    const defaultContent = {
      "command": "node",
      "args": ["..."],
      "env": {}
    };
    
    const nodeSel = document.getElementById('unified-node-select');
    const node = nodeSel ? nodeSel.value : '';
    fetch('/api/plugins', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ filename, content: JSON.stringify(defaultContent, null, 2), node: node })
    }).then(res => {
      if (res.ok) fetchPlugins();
      else res.json().then(d => alert('Failed to create plugin: ' + d.error));
    }).catch(err => alert('Failed to create plugin: ' + err.message));
  }
};


// ── Guacamole & VNC Touch Integrations ─────────────────────────────────────────
let guac = null;
let guacTunnel = null;
const guacDisplay = document.getElementById('gui-display');
let activeGuiDisplay = null;
let activeGuiToken = null;
let activeGuiCommand = '';
let touchInput = null;
let activeTouchMode = 'touchscreen'; // 'touchscreen' or 'touchpad'
let lastMouseX = 0;
let lastMouseY = 0;
let leftMouseDown = false;

function updateVncTouchpadOverlay() {
  const overlay = document.getElementById('vnc-touchpad-overlay');
  if (overlay) {
    overlay.style.display = activeTouchMode === 'touchpad' ? 'block' : 'none';
  }
}

const btnVncTouchMode = document.getElementById('btn-vnc-touch-mode');
if (btnVncTouchMode) btnVncTouchMode.onclick = () => {
  if (activeTouchMode === 'touchscreen') {
    activeTouchMode = 'touchpad';
    btnVncTouchMode.textContent = 'Touchpad';
    btnVncTouchMode.classList.remove('active-state');
  } else {
    activeTouchMode = 'touchscreen';
    btnVncTouchMode.textContent = 'Direct';
    btnVncTouchMode.classList.add('active-state');
    
    // Release drag lock if returning to direct mode
    if (leftMouseDown) {
      leftMouseDown = false;
      const btnGuacLLock = document.getElementById('btn-guac-l-lock');
      if (btnGuacLLock) {
        btnGuacLLock.textContent = '🔓 Drag Lock';
        btnGuacLLock.style.background = 'rgba(30, 41, 59, 0.8)';
        btnGuacLLock.style.color = '#fff';
      }
      if (guac) {
        const releaseState = new Guacamole.Mouse.State(lastMouseX, lastMouseY, false, false, false, false, false);
        guac.sendMouseState(releaseState);
      }
    }
  }
  updateVncTouchpadOverlay();
  if (guac) {
    setupGuacTouch(guac.getDisplay().getElement());
  }
};

function setupGuacTouch(displayElement) {
  // Clear any mouse listeners
  displayElement.onmousedown = displayElement.onmouseup = displayElement.onmousemove = null;
  
  if (activeTouchMode === 'touchpad') {
    // touchpad mouse emulation
    const touchpad = new Guacamole.Touchpad(displayElement);
    touchpad.onmousedown = touchpad.onmouseup = touchpad.onmousemove = (mouseState) => {
      lastMouseX = mouseState.x;
      lastMouseY = mouseState.y;
      if (leftMouseDown) {
        mouseState.left = true; // force drag lock state
      }
      if (guac) guac.sendMouseState(mouseState);
    };
    touchInput = touchpad;
  } else {
    // touchscreen direct tap emulation
    const touchscreen = new Guacamole.Touchscreen(displayElement);
    touchscreen.onmousedown = touchscreen.onmouseup = touchscreen.onmousemove = (mouseState) => {
      const rect = displayElement.getBoundingClientRect();
      const scaleX = guac.getDisplay().getWidth() / (rect.width || 1);
      const scaleY = guac.getDisplay().getHeight() / (rect.height || 1);
      
      const x = (mouseState.x - rect.left) * scaleX;
      const y = (mouseState.y - rect.top) * scaleY;
      lastMouseX = x;
      lastMouseY = y;
      
      const scaledState = new Guacamole.Mouse.State(x, y, mouseState.left, mouseState.middle, mouseState.right, mouseState.up, mouseState.down);
      if (guac) guac.sendMouseState(scaledState);
    };
    touchInput = touchscreen;
  }

  // Custom multi-touch gestures
  displayElement.addEventListener('touchstart', (e) => {
    if (e.touches.length === 2) {
      e.preventDefault();
      sendGuacRightClick(e.touches[0]);
    } else if (e.touches.length === 3) {
      e.preventDefault();
      const helper = document.getElementById('gui-keyboard-helper');
      if (helper) {
        helper.focus();
        helper.select();
      }
    }
  }, { passive: false });
}

function sendGuacRightClick(touch) {
  if (!guac) return;
  const displayElement = guac.getDisplay().getElement();
  const rect = displayElement.getBoundingClientRect();
  const scaleX = guac.getDisplay().getWidth() / (rect.width || 1);
  const scaleY = guac.getDisplay().getHeight() / (rect.height || 1);
  const x = (touch.clientX - rect.left) * scaleX;
  const y = (touch.clientY - rect.top) * scaleY;
  
  const pressState = new Guacamole.Mouse.State(x, y, leftMouseDown, false, true, false, false);
  guac.sendMouseState(pressState);
  setTimeout(() => {
    const releaseState = new Guacamole.Mouse.State(x, y, leftMouseDown, false, false, false, false);
    guac.sendMouseState(releaseState);
  }, 100);
}

function sendGuacScroll(up) {
  if (!guac) return;
  const scrollState = new Guacamole.Mouse.State(lastMouseX, lastMouseY, leftMouseDown, false, false, up, !up);
  guac.sendMouseState(scrollState);
  setTimeout(() => {
    const releaseState = new Guacamole.Mouse.State(lastMouseX, lastMouseY, leftMouseDown, false, false, false, false);
    guac.sendMouseState(releaseState);
  }, 40);
}

// Bind VNC Touchpad overlay buttons
(function initVncTouchpadOverlayHandlers() {
  const btnGuacLLock = document.getElementById('btn-guac-l-lock');
  const btnGuacRClick = document.getElementById('btn-guac-r-click');
  const scrollStrip = document.getElementById('vnc-scroll-strip');
  
  if (btnGuacLLock) {
    btnGuacLLock.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      leftMouseDown = !leftMouseDown;
      if (leftMouseDown) {
        btnGuacLLock.textContent = '🔒 Locked';
        btnGuacLLock.style.background = 'var(--green)';
        btnGuacLLock.style.color = '#000';
      } else {
        btnGuacLLock.textContent = '🔓 Drag Lock';
        btnGuacLLock.style.background = 'rgba(30, 41, 59, 0.8)';
        btnGuacLLock.style.color = '#fff';
      }
      if (guac) {
        const state = new Guacamole.Mouse.State(lastMouseX, lastMouseY, leftMouseDown, false, false, false, false);
        guac.sendMouseState(state);
      }
    };
    btnGuacLLock.addEventListener('touchstart', (e) => {
      e.preventDefault();
      e.stopPropagation();
      btnGuacLLock.click();
    }, { passive: false });
  }

  if (btnGuacRClick) {
    btnGuacRClick.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!guac) return;
      const pressState = new Guacamole.Mouse.State(lastMouseX, lastMouseY, leftMouseDown, false, true, false, false);
      guac.sendMouseState(pressState);
      setTimeout(() => {
        const releaseState = new Guacamole.Mouse.State(lastMouseX, lastMouseY, leftMouseDown, false, false, false, false);
        guac.sendMouseState(releaseState);
      }, 80);
    };
    btnGuacRClick.addEventListener('touchstart', (e) => {
      e.preventDefault();
      e.stopPropagation();
      btnGuacRClick.click();
    }, { passive: false });
  }

  if (scrollStrip) {
    let scrollTouchStartY = 0;
    scrollStrip.addEventListener('touchstart', (e) => {
      e.preventDefault();
      if (e.touches.length > 0) {
        scrollTouchStartY = e.touches[0].clientY;
      }
    }, { passive: false });
    
    scrollStrip.addEventListener('touchmove', (e) => {
      e.preventDefault();
      if (e.touches.length > 0 && guac) {
        const currentY = e.touches[0].clientY;
        const deltaY = currentY - scrollTouchStartY;
        if (Math.abs(deltaY) >= 8) {
          sendGuacScroll(deltaY < 0);
          scrollTouchStartY = currentY;
        }
      }
    }, { passive: false });
  }
})();

async function startGuiSession(command) {
  const container = document.getElementById('gui-display-container');
  const width = container.clientWidth || 360;
  const height = container.clientHeight || 280;
  document.getElementById('gui-loading').style.display = 'flex';
  
  let node_id = '';
  if (activeCardId && terminalCards[activeCardId]) {
    node_id = terminalCards[activeCardId].node;
  }
  
  try {
    const resp = await fetch('/api/gui/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ command, width, height, node_id })
    });
    const data = await resp.json();
    if (data.status === 'success') {
      activeGuiDisplay = data.display;
      activeGuiNode = node_id;
      activeGuiToken = data.token;
      activeGuiCommand = command;
      connectGuacamole(data.token, width, height);
    } else {
      alert("Failed: " + data.message);
      document.getElementById('gui-loading').style.display = 'none';
    }
  } catch (err) {
    console.error(err);
    document.getElementById('gui-loading').style.display = 'none';
  }
}

function connectGuacamole(token, width, height) {
  if (guac) {
    try { guac.disconnect(); } catch(e) {}
    guac = null;
  }
  const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws';
  const wsUrl = (wsProto === 'wss:' ? 'wss://' : 'ws://') + window.location.host + '/ws/guac';
  guacTunnel = new Guacamole.WebSocketTunnel(wsUrl);
  
  const originalSendMessage = guacTunnel.sendMessage;
  guacTunnel.sendMessage = function() {
    const args = Array.from(arguments);
    if (args[0] === "select") args[1] = "vnc";
    const safeArgs = args.map(arg => arg === undefined || arg === null ? "" : arg);
    return originalSendMessage.apply(this, safeArgs);
  };

  guac = new Guacamole.Client(guacTunnel);
  const displayElement = guac.getDisplay().getElement();
  guacDisplay.innerHTML = '';
  guacDisplay.appendChild(displayElement);
  
  guac.onstatechange = (state) => {
    if (state === 3) { // CONNECTED
      document.getElementById('gui-loading').style.display = 'none';
      document.getElementById('gui-keyboard-helper').focus();
      
      // Try to sync initial clipboard to remote
      if (navigator.clipboard && navigator.clipboard.readText) {
        navigator.clipboard.readText().then(text => {
          if (text && guac) {
            const stream = guac.createClipboardStream("text/plain");
            const writer = new Guacamole.StringWriter(stream);
            writer.sendText(text);
            writer.sendEnd();
          }
        }).catch(err => console.log("Initial clipboard read denied:", err));
      }
    } else if (state === 5) {
      document.getElementById('gui-loading').style.display = 'none';
    }
  };
  
  guac.onclipboard = (stream, mimetype) => {
    if (mimetype.startsWith('text/')) {
      const reader = new Guacamole.StringReader(stream);
      let text = "";
      reader.ontext = (t) => { text += t; };
      reader.onend = () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).catch(err => {
            console.log("Remote clipboard received but could not write to local:", err);
          });
        }
      };
    }
  };

  
  guac.connect('token=' + encodeURIComponent(token) + '&width=' + width + '&height=' + height);
  setupGuacTouch(displayElement);
  updateVncTouchpadOverlay();
}

// Push local clipboard to VNC on paste or focus
window.addEventListener('paste', (e) => {
  const tabContentGui = document.getElementById('tab-content-gui');
  const isGuiActive = tabContentGui && tabContentGui.style.display !== 'none';
  if (guac && isGuiActive) {
    const text = (e.clipboardData || window.clipboardData).getData('text');
    if (text) {
      const stream = guac.createClipboardStream("text/plain");
      const writer = new Guacamole.StringWriter(stream);
      writer.sendText(text);
      writer.sendEnd();
    }
  }
});

window.addEventListener('focus', () => {
  const tabContentGui = document.getElementById('tab-content-gui');
  const isGuiActive = tabContentGui && tabContentGui.style.display !== 'none';
  if (guac && isGuiActive && navigator.clipboard && navigator.clipboard.readText) {
    navigator.clipboard.readText().then(text => {
      if (text) {
        const stream = guac.createClipboardStream("text/plain");
        const writer = new Guacamole.StringWriter(stream);
        writer.sendText(text);
        writer.sendEnd();
      }
    }).catch(err => { /* Ignore lack of permission */ });
  }
});

// ── Terminal Integration ──────────────────────────────────────────────────────
let terminalCards = {};
let nextCardId = 1;
let activeCardId = null;

async function updateVoiceTarget(node, socket, session) {
  await fetch('/api/tmux/target', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ node: node || '', socket: socket || '', session: session || '' })
  });
}

function updateCardIframe(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  const node = card.node || '';
  const socket = card.socket || '';
  const session = card.session || '';
  
  // Resolve theme
  const key = `${node}:${socket}:${session}`;
  let theme = null;
  try {
    const mapping = JSON.parse(localStorage.getItem('viewport-themes') || '{}');
    if (mapping[key]) {
      theme = mapping[key];
    } else if (mapping[`card-${cardId}`]) {
      theme = mapping[`card-${cardId}`];
    }
  } catch (e) {}
  
  if (!theme) {
    if (cardId === 0) {
      theme = localStorage.getItem('active-theme') || 'catppuccin_mocha';
    } else {
      const themes = ['catppuccin_mocha', 'tokyonight', 'gruvbox_dark', 'nord', 'one_dark', 'dracula', 'solarized_dark', 'catppuccin_latte', 'kanagawa', 'rose_pine', 'everforest_dark', 'aura', 'monokai_pro', 'poimandres', 'nightfly'];
      theme = themes[cardId % themes.length];
    }
  }
  
  // Apply theme class to card element
  if (card.theme && card.theme !== theme) {
    card.element.classList.remove(`theme-${card.theme}`);
  }
  card.theme = theme;
  card.element.classList.add(`theme-${theme}`);
  
  // If active card, sync dashboard theme
  if (activeCardId === cardId) {
    const themeSel = document.getElementById('global-theme-select');
    if (themeSel) {
      themeSel.value = theme;
    }
    applyDashboardTheme(theme);
  }
  
  card.iframe.src = `/terminal?session=${encodeURIComponent(session)}&node=${encodeURIComponent(node)}&socket=${encodeURIComponent(socket)}&theme=${encodeURIComponent(theme)}&desktop=1`;
}

function fitAllTerminals() {
  for (const id in terminalCards) {
    const card = terminalCards[id];
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*');
    }
  }
}

window.resetTerminalContainers = function() {
  for (const id in terminalCards) {
    const card = terminalCards[id];
    if (document.fullscreenElement === card.element || card.isPip) {
      continue;
    }
    const iframeContainer = card.iframe.parentElement;
    if (iframeContainer) {
      // Reset height to default so iframe can measure without height constraints.
      // Do NOT set width inline, letting CSS layout determine the available width.
      iframeContainer.style.height = '740px';
    }
  }
};

async function syncUnifiedDropdownsForCard(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  
  const nodeSel = document.getElementById('unified-node-select');
  const profileSel = document.getElementById('unified-profile-select');
  const socketSel = document.getElementById('unified-socket-select');
  const sessionSel = document.getElementById('unified-session-select');
  const windowSel = document.getElementById('unified-window-select');
  const paneSel = document.getElementById('unified-pane-select');
  
  if (!nodeSel || !profileSel || !socketSel || !sessionSel || !windowSel || !paneSel) return;
  
  nodeSel.disabled = true;
  profileSel.disabled = true;
  socketSel.disabled = true;
  sessionSel.disabled = true;
  windowSel.disabled = true;
  paneSel.disabled = true;
  
  try {
    // 1. Fetch Nodes, Sessions/Workspaces, and Target in parallel
    const [nodesData, sessionsData, targetData] = await Promise.all([
      fetch('/api/tmux/nodes').then(r => r.json()).catch(() => ({})),
      fetchAllSessionsAndWorkspaces(card.node),
      fetch('/api/tmux/target').then(r => r.json()).catch(() => ({}))
    ]);

    // Populate Nodes/Devices dropdown
    if (nodesData.nodes) {
      let optionsHTML = nodesData.nodes.map(n => `<option value="${n.node_id === 'local' ? '' : n.node_id}">${n.name}</option>`);
      
      const currentNodeValue = card.node || '';
      const nodeExists = nodesData.nodes.some(n => (n.node_id === 'local' ? '' : n.node_id) === currentNodeValue);
      
      if (!nodeExists && currentNodeValue) {
        optionsHTML.push(`<option value="${currentNodeValue}">Remote (${currentNodeValue})</option>`);
      }
      
      nodeSel.innerHTML = optionsHTML.join('');
      nodeSel.value = currentNodeValue;
      card.node = nodeSel.value;
    }
    
    const { sessions, workspaces } = sessionsData;
    if (workspaces) {
      Object.assign(sessionWorkspaces, workspaces);
    }
    
    // Get unique profiles/workspaces
    const uniqueProfiles = [...new Set(Object.values(sessionWorkspaces))];
    profileSel.innerHTML = uniqueProfiles.map(p => `<option value="${p}">${p}</option>`).join('');
    
    // Get active workspace/profile name
    let activeSessionName = card.session || targetData.resolved_session || 'lte';
    let activeSocketName = card.socket || targetData.socket || 'lte';
    let activeWorkspaceName = sessionWorkspaces[activeSessionName + ':' + activeSocketName] || targetData.resolved_workspace || 'lte';
    
    if (uniqueProfiles.includes(activeWorkspaceName)) {
      profileSel.value = activeWorkspaceName;
    } else if (uniqueProfiles.length > 0) {
      profileSel.value = uniqueProfiles[0];
      activeWorkspaceName = uniqueProfiles[0];
    }
    
    
    // 2.5 Populate Sockets
    const uniqueSockets = [...new Set(sessions.map(s => s.socket))];
    if (uniqueSockets.length === 0) uniqueSockets.push('lte');
    socketSel.innerHTML = uniqueSockets.map(s => `<option value="${s}">${s}</option>`).join('');
    
    let activeSocketName = card.socket || targetData.socket || 'lte';
    if (!uniqueSockets.includes(activeSocketName)) {
      activeSocketName = uniqueSockets[0];
    }
    socketSel.value = activeSocketName;
    card.socket = activeSocketName;
    
    // Filter sessions by selected socket
    let socketSessions = sessions.filter(s => s.socket === activeSocketName);

    // 3. Filter and populate Sessions dropdown for the selected Profile
    let profileSessions = socketSessions.filter(s => (sessionWorkspaces[s.name + ':' + s.socket] || 'lte') === activeWorkspaceName);
    if (profileSessions.length === 0) {
      profileSessions = socketSessions;
    }
    
    sessionSel.innerHTML = profileSessions.map(s => `<option value="${s.name}">${s.name}</option>`).join('');
    
    const finalSession = card.session || activeSessionName || (socketSessions[0] ? socketSessions[0].name : '');
    
    sessionSel.value = finalSession || '';
    card.session = finalSession;
    
    
    // 4. Fetch the active tmux tree for this node & socket
    const treeResp = await fetch(`/api/tmux/tree?socket=${encodeURIComponent(card.socket)}&node=${encodeURIComponent(card.node)}`);
    const treeData = await treeResp.json();
    currentTmuxTree = treeData.tree || {};
    
    // 5. Populate Windows
    const sessionWindows = currentTmuxTree[finalSession] || [];
    windowSel.innerHTML = sessionWindows.map(w => `<option value="${w.index}">${w.index}: ${w.name}</option>`).join('');
    
    const activeWin = sessionWindows.find(w => w.active) || sessionWindows[0];
    windowSel.value = activeWin ? activeWin.index : '';
    
    // 6. Populate Panes
    const windowPanes = activeWin ? (activeWin.panes || []) : [];
    paneSel.innerHTML = windowPanes.map(p => `<option value="${p.index}">${p.index}: ${p.title || 'shell'}</option>`).join('');
    
    const activePane = windowPanes.find(p => p.active) || windowPanes[0];
    paneSel.value = activePane ? activePane.index : '';
    
  } catch (err) {
    console.error("Error syncing unified dropdowns:", err);
  } finally {
    nodeSel.disabled = false;
    profileSel.disabled = false;
    socketSel.disabled = false;
    sessionSel.disabled = false;
    windowSel.disabled = false;
    paneSel.disabled = false;
    updateHeaderDeviceAndWorkspace();
  }
}

async function fetchAllSessionsAndWorkspaces(node) {
  let sessions = [];
  let workspaces = {};
  
  try {
    const socketsResp = await fetch(`/api/tmux/sockets?node=${encodeURIComponent(node)}`);
    const socketsData = await socketsResp.json();
    const sockets = socketsData.sockets || ['default'];
    
    const results = await Promise.all(sockets.map(async (socket) => {
      try {
        const resp = await fetch(`/api/tmux/sessions?socket=${encodeURIComponent(socket)}&node=${encodeURIComponent(node)}`);
        const data = await resp.json();
        return { socket, data };
      } catch (e) {
        console.error(`Error fetching sessions for socket ${socket}:`, e);
        return { socket, data: null };
      }
    }));
    
    for (const { socket, data } of results) {
      if (data && data.sessions) {
        data.sessions.forEach(s => {
          const sName = typeof s === 'object' ? s.name : s;
          sessions.push({ name: sName, socket: socket });
          const wsProfile = (data.workspaces && data.workspaces[sName]) ? data.workspaces[sName] : 'default';
          workspaces[sName + ':' + socket] = wsProfile;
        });
      }
    }
  } catch (err) {
    console.error("Error fetching sockets:", err);
  }
  return { sessions, workspaces };
}

function getShortDeviceName(nodeId, fullName) {
  if (!nodeId || nodeId === 'local') return 'Local';
  if (fullName) {
    const match = fullName.match(/\(([^)]+)\)/);
    if (match) return match[1];
    return fullName.split(' ')[0];
  }
  return nodeId;
}

function updateHeaderDeviceAndWorkspace() {
  const subtitleEl = document.getElementById('header-subtitle');
  if (!subtitleEl) return;
  
  if (!activeCardId || !terminalCards[activeCardId]) {
    subtitleEl.textContent = 'Mobile Companion';
    document.title = 'unix-hub — Companion';
    return;
  }
  
  const card = terminalCards[activeCardId];
  
  let shortNode = 'Local';
  const nodeSel = document.getElementById('unified-node-select');
  if (nodeSel && nodeSel.selectedIndex !== -1) {
    const selectedOptionText = nodeSel.options[nodeSel.selectedIndex].text;
    shortNode = getShortDeviceName(nodeSel.value, selectedOptionText);
  } else if (card.node) {
    shortNode = getShortDeviceName(card.node, card.node);
  }
  
  let workspace = 'default';
  const profileSel = document.getElementById('unified-profile-select');
  if (profileSel && profileSel.value) {
    workspace = profileSel.value;
  } else {
    workspace = lastActiveWorkspace || 'lte';
  }
  
  subtitleEl.innerHTML = `<span style="color: var(--accent2); font-weight: 600;">${shortNode}</span> <span style="color: var(--muted); margin: 0 0.2rem;">•</span> [${workspace}]`;
  document.title = `${shortNode} [${workspace}] — unix-hub`;
}

function initUnifiedControls() {
  const nodeSel = document.getElementById('unified-node-select');
  const profileSel = document.getElementById('unified-profile-select');
  const socketSel = document.getElementById('unified-socket-select');
  const sessionSel = document.getElementById('unified-session-select');
  const windowSel = document.getElementById('unified-window-select');
  const paneSel = document.getElementById('unified-pane-select');
  
  if (nodeSel) {
    nodeSel.onchange = async () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      card.node = nodeSel.value;
      
      await syncSocketsAndSessionsForActiveCard();
      updateCardIframe(activeCardId);
      await updateVoiceTarget(card.node, card.socket, card.session);
      saveViewportStack();
      
      // Also reload plugins if the plugins tab is currently active
      if (panelPlugins && panelPlugins.classList.contains('active')) {
        fetchPlugins();
      }
    };
  }
  
  if (profileSel) {
    profileSel.onchange = async () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      const selectedProfile = profileSel.value;
      
      const { sessions } = await fetchAllSessionsAndWorkspaces(card.node);
      const profileSessions = sessions.filter(s => (sessionWorkspaces[s.name + ':' + s.socket] || 'lte') === selectedProfile);
      const nextSessionObj = profileSessions[0] || { name: '', socket: 'default' };
      
      card.session = nextSessionObj.name;
      card.socket = nextSessionObj.socket;
      
      await syncSocketsAndSessionsForActiveCard();
      updateCardIframe(activeCardId);
      await updateVoiceTarget(card.node, card.socket, card.session);
      saveViewportStack();
    };
  }
  
  if (sessionSel) {
    sessionSel.onchange = async () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      const val = sessionSel.value;
      if (val) {
        card.session = val;
      } else {
        card.session = '';
      }
      
      await syncSocketsAndSessionsForActiveCard();
      updateCardIframe(activeCardId);
      await updateVoiceTarget(card.node, card.socket, card.session);
      saveViewportStack();
    };
  }

  if (windowSel) {
    windowSel.onchange = async () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      const sessName = card.session || lastActiveSession;
      const windowIndex = windowSel.value;
      
      try {
        await fetch('/api/tmux/select-window', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session: sessName, window: windowIndex, socket: card.socket, node: card.node })
        });
        await syncUnifiedDropdownsForCard(activeCardId);
      } catch (err) {
        console.error(err);
      }
    };
  }
  
  if (paneSel) {
    paneSel.onchange = async () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      const sessName = card.session || lastActiveSession;
      const windowIndex = windowSel.value;
      const paneIndex = paneSel.value;
      
      try {
        await fetch('/api/tmux/select-pane', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session: sessName, window: windowIndex, pane: paneIndex, socket: card.socket, node: card.node })
        });
        await syncUnifiedDropdownsForCard(activeCardId);
      } catch (err) {
        console.error(err);
      }
    };
  }
  
  const btnZoom = document.getElementById('unified-zoom-btn');
  if (btnZoom) {
    btnZoom.onclick = (e) => {
      e.stopPropagation();
      if (activeCardId) toggleCardFullscreen(activeCardId);
    };
  }
  
  const btnKey = document.getElementById('unified-key-btn');
  if (btnKey) {
    btnKey.onclick = (e) => {
      e.stopPropagation();
      if (activeCardId) openTmuxMacros();
    };
  }
  
  const btnClose = document.getElementById('unified-close-btn');
  if (btnClose) {
    btnClose.onclick = (e) => {
      e.stopPropagation();
      if (activeCardId) removeTerminalCard(activeCardId);
    };
  }
}

let activeMicCardId = null;

// Speech-to-Text Terminal Engine & Intent Matcher
let speechRecognizer = null;
let isSpeechActive = false;

function initSpeechRecognition() {
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) return;

  speechRecognizer = new SpeechRecognition();
  speechRecognizer.continuous = true;
  speechRecognizer.interimResults = false;
  speechRecognizer.lang = 'en-US';

  speechRecognizer.onresult = (event) => {
    for (let i = event.resultIndex; i < event.results.length; i++) {
      if (event.results[i].isFinal) {
        const transcript = event.results[i][0].transcript.trim().toLowerCase();
        processVoiceCommand(transcript);
      }
    }
  };

  speechRecognizer.onerror = (e) => {
    console.warn("Speech recognition error:", e);
  };
}

function processVoiceCommand(transcript) {
  if (!transcript) return;
  const targetCardId = activeMicCardId !== null ? activeMicCardId : activeCardId;
  if (targetCardId === null || !terminalCards[targetCardId]) return;
  
  const card = terminalCards[targetCardId];
  if (!card.iframe || !card.iframe.contentWindow) return;

  // Voice Intent Matcher Shortcuts
  if (transcript.includes('split vertical') || transcript.includes('split v')) {
    card.iframe.contentWindow.postMessage({ type: 'send_key', key: 'tmux-split-v' }, '*');
  } else if (transcript.includes('split horizontal') || transcript.includes('split h')) {
    card.iframe.contentWindow.postMessage({ type: 'send_key', key: 'tmux-split-h' }, '*');
  } else if (transcript.includes('zoom pane') || transcript.includes('toggle zoom')) {
    card.iframe.contentWindow.postMessage({ type: 'send_key', key: 'zoom' }, '*');
  } else if (transcript.includes('clear screen') || transcript.includes('clear terminal')) {
    card.iframe.contentWindow.postMessage({ type: 'send_action', action: 'clear' }, '*');
  } else {
    // Pipe raw transcribed text to active terminal prompt with Enter
    card.iframe.contentWindow.postMessage({ type: 'send_key', key: transcript + '\r' }, '*');
  }
}

function startSpeechRecognition() {
  if (!speechRecognizer) initSpeechRecognition();
  if (speechRecognizer && !isSpeechActive) {
    try {
      speechRecognizer.start();
      isSpeechActive = true;
    } catch(e) {}
  }
}

function stopSpeechRecognition() {
  if (speechRecognizer && isSpeechActive) {
    try {
      speechRecognizer.stop();
      isSpeechActive = false;
    } catch(e) {}
  }
}

async function toggleCardMic(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  
  // If clicking the currently active mic, turn it off
  if (activeMicCardId === cardId) {
    disconnect(); // Stops WebRTC stream
    stopSpeechRecognition();
    activeMicCardId = null;
    updateCardMicVisuals();
    return;
  }
  
  // Switch to this card
  await updateVoiceTarget(card.node, card.socket, card.session);
  activeMicCardId = cardId;
  
  // Update visual state for all cards
  updateCardMicVisuals();
  startSpeechRecognition();
  
  // If stream is not running, start it
  if (!pc || pc.connectionState === 'closed') {
    connect();
  }
}

function updateCardMicVisuals() {
  for (const id in terminalCards) {
    const btn = terminalCards[id].element.querySelector(`#card-mic-${id}`);
    if (btn) {
      if (activeMicCardId === Number(id)) {
        btn.style.color = 'var(--status-err)';
        btn.style.textShadow = '0 0 8px var(--status-err)';
      } else {
        btn.style.color = 'var(--text-dim)';
        btn.style.textShadow = 'none';
      }
    }
  }
}

async function syncSocketsAndSessionsForActiveCard() {
  await syncUnifiedDropdownsForCard(activeCardId);
}

async function syncSessionsForActiveCard() {
  await syncUnifiedDropdownsForCard(activeCardId);
}

async function addTerminalCard(initialNode = '', initialSocket = '', initialSession = '', initialTheme = '') {
  const cardId = nextCardId++;
  const cardEl = document.createElement('div');
  cardEl.className = 'terminal-card-instance';
  cardEl.id = `card-${cardId}`;
  cardEl.style.position = 'relative';
  
  const NODE_VIEWPORTS = {
    'bl': { width: 1256, height: 740 },
    'local': { width: 1256, height: 740 },
    'default': { width: 1256, height: 740 }
  };
  const cleanNode = (initialNode || '').trim().toLowerCase();
  const nodeDim = NODE_VIEWPORTS[cleanNode] || NODE_VIEWPORTS['default'];
  
  cardEl.innerHTML = `
    <div class="card-header-bar" style="height: 36px; display: flex; align-items: center; justify-content: space-between; padding: 0 10px; background: linear-gradient(to bottom, rgba(30, 30, 46, 0.95), rgba(24, 24, 37, 0.98)); border-bottom: 1px solid rgba(255,255,255,0.08); cursor: pointer; user-select: none;">
      <div style="display: flex; align-items: center; gap: 6px; flex-shrink: 1; min-width: 0; overflow: hidden;">
        <div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">
          <button class="mac-traffic-light red" onclick="removeTerminalCard(${cardId}); event.stopPropagation();" title="Close"></button>
          <button class="mac-traffic-light yellow" onclick="pipCard(${cardId}); event.stopPropagation();" title="Minimize/PiP"></button>
          <button class="mac-traffic-light green" onclick="toggleCardFullscreen(${cardId}); event.stopPropagation();" title="Maximize"></button>
        </div>
        <span class="status-indicator-dot" id="card-dot-${cardId}" style="width: 7px; height: 7px; margin: 0 2px 0 6px; border-radius: 50%; flex-shrink: 0;"></span>
        <span style="font-size: 0.78rem; color: rgba(255,255,255,0.9); font-weight: 600; letter-spacing: 0.3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex-shrink: 1;">Terminal ${cardId}</span>
        <div class="card-stepper-wrap" style="display: inline-flex; align-items: center; gap: 2px; background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.15); border-radius: 12px; padding: 1px 6px; margin-left: 6px; flex-shrink: 0; backdrop-filter: blur(8px);">
          <button onclick="switchToPrevCard(${cardId}); event.stopPropagation();" style="background: none; border: none; color: rgba(255,255,255,0.6); font-size: 0.62rem; padding: 0 2px; cursor: pointer; line-height: 1; transition: color 0.15s;" onmouseover="this.style.color='#89b4fa'" onmouseout="this.style.color='rgba(255,255,255,0.6)'" title="Previous Terminal (◄)">◄</button>
          <span id="card-stepper-label-${cardId}" onclick="openViewportDrawer(); event.stopPropagation();" style="font-size: 0.7rem; font-weight: 700; color: #60a5fa; padding: 0 3px; cursor: pointer; user-select: none;" title="Open Active Viewports Overlay">1/1</span>
          <button onclick="switchToNextCard(${cardId}); event.stopPropagation();" style="background: none; border: none; color: rgba(255,255,255,0.6); font-size: 0.62rem; padding: 0 2px; cursor: pointer; line-height: 1; transition: color 0.15s;" onmouseover="this.style.color='#89b4fa'" onmouseout="this.style.color='rgba(255,255,255,0.6)'" title="Next Terminal (►)">►</button>
        </div>
      </div>
      <div style="display: flex; gap: 8px; align-items: center; flex-shrink: 0; margin-left: 6px;">
        <button onclick="sendActionToCard(${cardId}, 'split-horizontal'); event.stopPropagation();" title="Split Horizontally (🥞)" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">⬓</button>
        <button onclick="sendActionToCard(${cardId}, 'split-vertical'); event.stopPropagation();" title="Split Vertically (🪟)" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">⬒</button>
        <button onclick="sendActionToCard(${cardId}, 'zoom'); event.stopPropagation();" title="Zoom Pane (🔍)" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">🔍</button>
        <button onclick="sendActionToCard(${cardId}, 'kill-pane'); event.stopPropagation();" title="Kill Pane (❌)" style="background: none; border: none; color: #fca5a5; cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fef2f2'" onmouseout="this.style.color='#fca5a5'">❌</button>
        <div style="width: 1px; height: 12px; background: rgba(255,255,255,0.2); margin: 0 2px;"></div>
        <button onclick="setActiveCard(${cardId}); document.getElementById('terminal-photo-upload').click(); event.stopPropagation();" title="Upload Photo to Terminal (📷)" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">📷</button>
        <button onclick="setActiveCard(${cardId}); openTextInjectModal(); event.stopPropagation();" title="Inject Text (💬)" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">💬</button>
        <button onclick="popOutCard(${cardId}); event.stopPropagation();" title="Pop Out" style="background: none; border: none; color: rgba(255,255,255,0.5); cursor: pointer; font-size: 0.85rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.5)'">⧉</button>
        <button onclick="openMobileQuickSheet(${cardId}); event.stopPropagation();" title="Quick Actions" style="background: none; border: none; color: rgba(255,255,255,0.8); cursor: pointer; font-size: 0.9rem; padding: 0; transition: color 0.2s;" onmouseover="this.style.color='#fff'" onmouseout="this.style.color='rgba(255,255,255,0.8)'">⚙️</button>
      </div>
    </div>
    <div class="iframe-wrap" style="position: relative; width: ${nodeDim.width}px; max-width: 100%; height: ${nodeDim.height}px; background: #000; overflow: hidden; margin: 0 auto; border-bottom-left-radius: 12px; border-bottom-right-radius: 12px; resize: both; min-width: 300px; min-height: 200px;">
      <iframe id="card-iframe-${cardId}" style="width: 100%; height: 100%; border: none;" src="about:blank" allowfullscreen allow="fullscreen"></iframe>
    </div>
  `;
  
  document.getElementById('terminal-stack-container').appendChild(cardEl);
  
  const iframe = cardEl.querySelector(`#card-iframe-${cardId}`);
  const dotEl = cardEl.querySelector(`#card-dot-${cardId}`);
  
  const headerBar = cardEl.querySelector('.card-header-bar');
  if (headerBar) {
    headerBar.addEventListener('dblclick', (e) => {
      toggleCardFullscreen(cardId);
    });

    let touchStartX = 0;
    let touchStartY = 0;
    headerBar.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length === 1) {
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
      }
    }, { passive: true });

    headerBar.addEventListener('touchend', (e) => {
      if (e.changedTouches && e.changedTouches.length === 1) {
        const deltaX = e.changedTouches[0].clientX - touchStartX;
        const deltaY = e.changedTouches[0].clientY - touchStartY;
        if (Math.abs(deltaX) > 50 && Math.abs(deltaX) > Math.abs(deltaY) * 1.5) {
          const cardIds = Object.keys(terminalCards).map(Number);
          const currentIndex = cardIds.indexOf(cardId);
          if (deltaX < 0 && currentIndex < cardIds.length - 1) {
            setActiveCard(cardIds[currentIndex + 1]);
          } else if (deltaX > 0 && currentIndex > 0) {
            setActiveCard(cardIds[currentIndex - 1]);
          }
        }
      }
    }, { passive: true });
  }
  
  const cardData = {
    id: cardId,
    node: initialNode || 'local',
    socket: initialSocket || 'lte',
    session: initialSession || (cardId === 1 ? 'default' : `main_${cardId}`),
    iframe: iframe,
    element: cardEl,
    dot: dotEl,
    status: 'disconnected',
    theme: initialTheme || ''
  };
  terminalCards[cardId] = cardData;
  
  cardEl.addEventListener('click', (e) => {
    setActiveCard(cardId);
  });
  
  const cardCount = Object.keys(terminalCards).length;
  const stackContainer = document.getElementById('terminal-stack-container');
  if (stackContainer && window.innerWidth > 768) {
    stackContainer.classList.remove('columns-1', 'columns-2', 'columns-3');
    const targetCols = Math.min(3, Math.max(1, cardCount));
    stackContainer.classList.add(`columns-${targetCols}`);
  }

  updateCardIframe(cardId);
  setActiveCard(cardId);
  updateEmptyWorkspaceState(false);
  updateTabGroupOptions();
  applyTabGroupFilter();
  updateViewportSwitcherPills();
  if (typeof updateNavControlsVisibility === 'function') {
    updateNavControlsVisibility();
  }
  saveViewportStack();
}

function openViewportDrawer() {
  const modal = document.getElementById('modal-viewport-drawer');
  if (modal) modal.style.display = 'flex';
  updateViewportDrawer();
}
window.openViewportDrawer = openViewportDrawer;

function closeViewportDrawer() {
  const modal = document.getElementById('modal-viewport-drawer');
  if (modal) modal.style.display = 'none';
}
window.closeViewportDrawer = closeViewportDrawer;

function updateWorkspaceModalState() {
  // 1. Sync theme select dropdown
  const activeTheme = localStorage.getItem('active-theme') || 'tokyonight';
  const themeSelect = document.getElementById('modal-workspace-theme-select');
  if (themeSelect) themeSelect.value = activeTheme;

  // 2. Highlight active column button
  const stackContainer = document.getElementById('terminal-stack-container');
  let cols = 1;
  if (stackContainer) {
    if (stackContainer.classList.contains('columns-3')) cols = 3;
    else if (stackContainer.classList.contains('columns-2')) cols = 2;
    else cols = 1;
  }
  updateGridColumnButtons(cols);

  // 3. Update Sync Input button state
  updateSyncInputButton(!!window.paneSyncEnabled);
}

function updateGridColumnButtons(cols) {
  const btns = document.querySelectorAll('.modal-grid-btn');
  btns.forEach(btn => {
    const num = parseInt(btn.dataset.cols, 10);
    if (num === cols) {
      btn.style.background = 'linear-gradient(135deg, rgba(137, 180, 250, 0.35) 0%, rgba(203, 166, 247, 0.35) 100%)';
      btn.style.borderColor = '#89b4fa';
      btn.style.color = '#ffffff';
      btn.style.boxShadow = '0 4px 16px rgba(137, 180, 250, 0.4)';
    } else {
      btn.style.background = 'rgba(255, 255, 255, 0.05)';
      btn.style.borderColor = 'rgba(255, 255, 255, 0.12)';
      btn.style.color = '#94a3b8';
      btn.style.boxShadow = 'none';
    }
  });
}

function updateSyncInputButton(enabled) {
  const btn = document.getElementById('modal-btn-sync-panes');
  if (!btn) return;
  if (enabled) {
    btn.style.background = 'linear-gradient(135deg, rgba(16, 185, 129, 0.25) 0%, rgba(52, 211, 153, 0.25) 100%)';
    btn.style.borderColor = '#10b981';
    btn.style.color = '#34d399';
    btn.style.boxShadow = '0 0 20px rgba(16, 185, 129, 0.3)';
    btn.innerHTML = '<span>🔗 Sync Inputs:</span> <span style="background: #10b981; color: #000; padding: 0.15rem 0.5rem; border-radius: 9999px; font-weight: 800; font-size: 0.72rem; margin-left: 0.4rem;">ACTIVE</span>';
  } else {
    btn.style.background = 'rgba(255, 255, 255, 0.05)';
    btn.style.borderColor = 'rgba(255, 255, 255, 0.12)';
    btn.style.color = '#94a3b8';
    btn.style.boxShadow = 'none';
    btn.innerHTML = '<span>🔗 Sync Inputs:</span> <span style="background: rgba(255,255,255,0.1); color: #94a3b8; padding: 0.15rem 0.5rem; border-radius: 9999px; font-weight: 700; font-size: 0.72rem; margin-left: 0.4rem;">OFF</span>';
  }
}

function setGridColumns(cols) {
  const stackContainer = document.getElementById('terminal-stack-container');
  if (stackContainer) {
    stackContainer.classList.remove('columns-1', 'columns-2', 'columns-3');
    stackContainer.classList.add(`columns-${cols}`);
  }
  updateGridColumnButtons(cols);
  if (typeof fitAllTerminals === 'function') fitAllTerminals();
}
window.setGridColumns = setGridColumns;

function toggleInputSync() {
  window.paneSyncEnabled = !window.paneSyncEnabled;
  updateSyncInputButton(window.paneSyncEnabled);
}
window.toggleInputSync = toggleInputSync;

function saveCurrentStackAsPreset() {
  const name = prompt("Enter preset layout name:", "custom-layout");
  if (!name) return;
  
  const stackContainer = document.getElementById('terminal-stack-container');
  let cols = 1;
  if (stackContainer) {
    if (stackContainer.classList.contains('columns-3')) cols = 3;
    else if (stackContainer.classList.contains('columns-2')) cols = 2;
  }
  
  const cards = Object.values(terminalCards).map(c => ({
    node: c.node,
    socket: c.socket,
    session: c.session,
    theme: c.theme
  }));
  
  const presets = JSON.parse(localStorage.getItem('workspace-user-presets') || '{}');
  presets[name] = { cols, cards };
  localStorage.setItem('workspace-user-presets', JSON.stringify(presets));
  
  alert(`Preset '${name}' saved successfully!`);
}
window.saveCurrentStackAsPreset = saveCurrentStackAsPreset;

function openWorkspaceToolsModal() {
  const modal = document.getElementById('modal-workspace-tools-menu');
  if (modal) modal.style.display = 'flex';
  updateWorkspaceModalState();
}
window.openWorkspaceToolsModal = openWorkspaceToolsModal;

function closeWorkspaceToolsModal() {
  const modal = document.getElementById('modal-workspace-tools-menu');
  if (modal) modal.style.display = 'none';
}
window.closeWorkspaceToolsModal = closeWorkspaceToolsModal;

document.addEventListener('click', (e) => {
  const panel = document.getElementById('workspace-tools-dropdown-panel');
  const btn = document.getElementById('btn-toggle-tools');
  if (panel && panel.classList.contains('open')) {
    if (btn && btn.contains(e.target)) return;
    if (!panel.contains(e.target)) {
      panel.classList.remove('open');
    }
  }
});

window.currentTabFilter = 'all';

window.applyTabGroupFilter = function() {
  const select = document.getElementById('tab-group-filter');
  if (select) {
    window.currentTabFilter = select.value;
  }
  
  const allCardIds = Object.keys(terminalCards).map(Number);
  const filteredIds = getFilteredCardIds();
  
  // Update visibility of cards
  allCardIds.forEach(id => {
    if (terminalCards[id] && terminalCards[id].element) {
      if (filteredIds.includes(id)) {
        terminalCards[id].element.style.display = (id === activeCardId) ? 'flex' : 'none';
      } else {
        terminalCards[id].element.style.display = 'none';
      }
    }
  });
  
  // If active card is hidden, switch to a visible one
  if (filteredIds.length > 0 && !filteredIds.includes(activeCardId)) {
    setActiveCard(filteredIds[0]);
  }
  
  updateViewportDrawer();
};

window.updateTabGroupOptions = function() {
  const select = document.getElementById('tab-group-filter');
  if (!select) return;
  
  const nodes = new Set();
  Object.keys(terminalCards).forEach(id => {
    if (terminalCards[id].node) {
      nodes.add(terminalCards[id].node);
    }
  });
  
  const currentValue = select.value;
  select.innerHTML = '<option value="all">[all]</option>';
  
  Array.from(nodes).sort().forEach(node => {
    const opt = document.createElement('option');
    opt.value = node;
    opt.textContent = node;
    select.appendChild(opt);
  });
  
  if (nodes.has(currentValue) || currentValue === 'all') {
    select.value = currentValue;
  } else {
    select.value = 'all';
    window.currentTabFilter = 'all';
  }
  
  select.style.display = nodes.size > 0 ? 'inline-block' : 'none';
};

window.getFilteredCardIds = function() {
  const cardIds = Object.keys(terminalCards).map(Number);
  if (window.currentTabFilter === 'all') return cardIds;
  return cardIds.filter(id => terminalCards[id].node === window.currentTabFilter);
};

function updateViewportDrawer() {
  const countEl = document.getElementById('header-viewports-count');
  const listEl = document.getElementById('viewport-drawer-list');
  const cardIds = getFilteredCardIds();
  
  if (countEl) countEl.textContent = cardIds.length;
  if (!listEl) return;
  
  if (cardIds.length === 0) {
    listEl.innerHTML = '<div style="color: var(--muted); text-align: center; padding: 1rem; font-size: 0.85rem;">No active viewports in this group</div>';
    return;
  }
  
  listEl.innerHTML = cardIds.map(id => {
    const isActive = (id === activeCardId);
    const card = terminalCards[id];
    const label = card ? (card.session ? `Terminal ${id} (${card.session})` : `Terminal ${id}`) : `Terminal ${id}`;
    const nodeLabel = card && card.node ? card.node.toUpperCase() : 'LOCAL';
    
    return `
      <div style="background: ${isActive ? 'rgba(59, 130, 246, 0.15)' : 'rgba(255,255,255,0.03)'}; border: 1px solid ${isActive ? '#3b82f6' : 'rgba(255,255,255,0.08)'}; border-radius: 10px; padding: 0.65rem 0.85rem; display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; transition: all 0.2s;">
        <div>
          <div style="font-size: 0.88rem; font-weight: 600; color: ${isActive ? '#60a5fa' : '#e2e8f0'}; display: flex; align-items: center; gap: 0.4rem;">
            <span style="width: 8px; height: 8px; border-radius: 50%; background: ${isActive ? '#3b82f6' : '#9ca3af'}; box-shadow: 0 0 6px ${isActive ? '#3b82f6' : 'transparent'};"></span>
            ${label}
          </div>
          <div style="font-size: 0.7rem; color: #94a3b8; margin-top: 0.2rem;">Node: ${nodeLabel} | Socket: ${card ? card.socket || 'lte' : 'default'}</div>
        </div>
        <div style="display: flex; gap: 0.35rem;">
          ${isActive ? '<span style="font-size: 0.7rem; background: rgba(59,130,246,0.25); color: #60a5fa; border: 1px solid #3b82f6; padding: 0.15rem 0.5rem; border-radius: 6px; font-weight: 600;">Active</span>' : `<button onclick="setActiveCard(${id}); closeViewportDrawer();" class="obsidian-btn" style="height: 26px; padding: 0 0.55rem; font-size: 0.72rem; font-weight: 600; background: rgba(255,255,255,0.08); border-color: rgba(255,255,255,0.15); color: #fff;">Switch</button>`}
          <button onclick="removeTerminalCard(${id}); updateViewportDrawer(); updateTabGroupOptions();" class="obsidian-btn" style="height: 26px; padding: 0 0.45rem; font-size: 0.7rem; background: rgba(239,68,68,0.2); border-color: #ef4444; color: #fca5a5;" title="Close Viewport">✕</button>
        </div>
      </div>
    `;
  }).join('');
  updateCardSteppers();
}
window.updateViewportSwitcherPills = updateViewportDrawer;

function switchToPrevCard(currentCardId) {
  const cardIds = getFilteredCardIds();
  if (cardIds.length <= 1) return;
  const currentIndex = cardIds.indexOf(currentCardId);
  const prevIndex = (currentIndex - 1 + cardIds.length) % cardIds.length;
  setActiveCard(cardIds[prevIndex]);
}
window.switchToPrevCard = switchToPrevCard;

function switchToNextCard(currentCardId) {
  const cardIds = getFilteredCardIds();
  if (cardIds.length <= 1) return;
  const currentIndex = cardIds.indexOf(currentCardId);
  const nextIndex = (currentIndex + 1) % cardIds.length;
  setActiveCard(cardIds[nextIndex]);
}
window.switchToNextCard = switchToNextCard;

function updateCardSteppers() {
  const cardIds = getFilteredCardIds();
  cardIds.forEach((id, idx) => {
    const labelEl = document.getElementById(`card-stepper-label-${id}`);
    if (labelEl) {
      labelEl.textContent = `${idx + 1}/${cardIds.length}`;
    }
  });
}
window.updateCardSteppers = updateCardSteppers;

function updateEmptyWorkspaceState(showEmpty) {
  let emptyState = document.getElementById('empty-workspace-state');
  const container = document.getElementById('terminal-stack-container') || document.getElementById('tab-content-terminal');
  if (!container) return;

  if (showEmpty) {
    if (!emptyState) {
      emptyState = document.createElement('div');
      emptyState.id = 'empty-workspace-state';
      emptyState.style.cssText = 'position: relative; width: 100%; min-height: 450px; display: flex; flex-direction: column; align-items: center; justify-content: center; background: radial-gradient(circle at center, rgba(30, 30, 46, 0.95), rgba(17, 17, 27, 0.98)); border-radius: 12px; border: 1px solid var(--border); padding: 2rem; z-index: 50; text-align: center; gap: 1.25rem; box-shadow: inset 0 0 40px rgba(0,0,0,0.5); margin: 1rem 0; box-sizing: border-box;';
      emptyState.innerHTML = `
        <div style="font-size: 3rem; background: rgba(137, 180, 250, 0.1); width: 80px; height: 80px; border-radius: 50%; display: flex; align-items: center; justify-content: center; border: 1px solid rgba(137, 180, 250, 0.3); margin-bottom: 0.5rem;">🖥️</div>
        <h2 style="margin: 0; font-size: 1.3rem; color: #fff; font-weight: 700; letter-spacing: 0.5px;">No Active Viewports</h2>
        <p style="margin: 0; font-size: 0.85rem; color: #a6adc8; max-width: 320px; line-height: 1.4;">Your workspace is currently empty. Spawn a new terminal view or select an environment preset.</p>
        <div style="display: flex; flex-direction: column; gap: 0.65rem; width: 100%; max-width: 260px; margin-top: 0.5rem;">
          <button onclick="addTerminalCard();" class="obsidian-btn" style="height: 42px; font-weight: 600; font-size: 0.85rem; background: rgba(16, 185, 129, 0.25); border-color: #10b981; color: #34d399; justify-content: center;">➕ New Terminal View</button>
          <button onclick="openAddView();" class="obsidian-btn" style="height: 42px; font-weight: 600; font-size: 0.85rem; background: rgba(59, 130, 246, 0.25); border-color: #3b82f6; color: #60a5fa; justify-content: center;">🌐 Explore Cluster Nodes</button>
          <button onclick="openMobileQuickSheet();" class="obsidian-btn" style="height: 42px; font-weight: 600; font-size: 0.85rem; background: rgba(168, 85, 247, 0.25); border-color: #a855f7; color: #c084fc; justify-content: center;">⚙️ Quick Action Options</button>
        </div>
      `;
      container.appendChild(emptyState);
    }
    emptyState.style.setProperty('display', 'flex', 'important');
  } else {
    if (emptyState) emptyState.style.setProperty('display', 'none', 'important');
  }
}
window.updateEmptyWorkspaceState = updateEmptyWorkspaceState;

function removeTerminalCard(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;

  if (card.pipWin && !card.pipWin.closed) {
    try { card.pipWin.close(); } catch(e) {}
  }

  if (activeMicCardId === cardId) {
    disconnect();
    activeMicCardId = null;
  }
  card.element.remove();
  delete terminalCards[cardId];
  
  const remainingIds = Object.keys(terminalCards);
  if (remainingIds.length > 0) {
    if (activeCardId === cardId) {
      setActiveCard(Number(remainingIds[remainingIds.length - 1]));
    }
    updateEmptyWorkspaceState(false);
  } else {
    activeCardId = null;
    const scopeBtn = document.getElementById('theme-scope-btn');
    if (scopeBtn) {
      scopeBtn.style.display = 'none';
    }
    updateEmptyWorkspaceState(true);
  }
  
  updateViewportSwitcherPills();
  if (typeof fitAllTerminals === 'function') {
    fitAllTerminals();
  }
  if (typeof updateNavControlsVisibility === 'function') {
    updateNavControlsVisibility();
  }
  saveViewportStack();
}

async function setActiveCard(cardId) {
  if (!terminalCards[cardId]) return;
  activeCardId = cardId;
  const btnGlobalKb = document.getElementById('btn-global-keyboard');
  if (btnGlobalKb) {
    btnGlobalKb.classList.remove('active-state');
  }
  for (const id in terminalCards) {
    const card = terminalCards[id];
    if (Number(id) === cardId) {
      card.element.classList.add('active-card');
      card.dot.classList.add('active-focused');
    } else {
      card.element.classList.remove('active-card');
      card.dot.classList.remove('active-focused');
    }
  }
  
  await syncUnifiedDropdownsForCard(cardId);
  
  const card = terminalCards[cardId];
  
  // Sync theme dropdown selector and dashboard theme
  const themeSel = document.getElementById('global-theme-select');
  if (themeSel && card.theme) {
    themeSel.value = card.theme;
  }
  applyDashboardTheme(card.theme || 'catppuccin_mocha');
  
  // Show theme scope button
  const scopeBtn = document.getElementById('theme-scope-btn');
  if (scopeBtn) {
    scopeBtn.style.display = 'inline-block';
  }
  
  const btnZoom = document.getElementById('unified-zoom-btn');
  if (btnZoom) {
    const isFullscreen = card.element.classList.contains('fullscreen-card');
    if (isFullscreen) {
      btnZoom.textContent = 'Minimize';
      btnZoom.style.background = 'rgba(239, 68, 68, 0.2)';
      btnZoom.style.borderColor = '#ef4444';
      btnZoom.style.color = '#fca5a5';
    } else {
      btnZoom.textContent = 'Zoom';
      btnZoom.style.background = '';
      btnZoom.style.borderColor = '';
      btnZoom.style.color = '';
    }
  }

  try {
    await updateVoiceTarget(card.node, card.socket, card.session);
  } catch (e) {
    console.error("Failed to set voice target for active card:", e);
  }
  updateViewportSwitcherPills();
  
  // Notify active card iframe xterm to re-fit canvas to new dimensions!
  if (card && card.iframe && card.iframe.contentWindow) {
    try {
      card.iframe.contentWindow.postMessage({ type: 'fit' }, '*');
      card.iframe.contentWindow.postMessage({ type: 'resize' }, '*');
    } catch (e) {}
  }
  if (typeof fitAllTerminals === 'function') {
    fitAllTerminals();
  }
  window.dispatchEvent(new Event('resize'));
}

const THEMES = {
  catppuccin_mocha: {
    '--bg': '#1e1e2e',
    '--surface': 'rgba(30, 30, 46, 0.75)',
    '--border': 'rgba(88, 91, 112, 0.15)',
    '--accent': '#89b4fa',
    '--accent-glow': 'rgba(137, 180, 250, 0.15)',
    '--accent2': '#f5c2e7',
    '--text': '#cdd6f4',
    '--muted': '#585b70'
  },
  tokyonight: {
    '--bg': '#1a1b26',
    '--surface': 'rgba(26, 27, 38, 0.8)',
    '--border': 'rgba(65, 72, 104, 0.15)',
    '--accent': '#7aa2f7',
    '--accent-glow': 'rgba(122, 162, 247, 0.15)',
    '--accent2': '#bb9af7',
    '--text': '#c0caf5',
    '--muted': '#565f89'
  },
  gruvbox_dark: {
    '--bg': '#282828',
    '--surface': 'rgba(40, 40, 40, 0.85)',
    '--border': 'rgba(146, 131, 116, 0.2)',
    '--accent': '#fabd2f',
    '--accent-glow': 'rgba(250, 189, 47, 0.15)',
    '--accent2': '#fe8019',
    '--text': '#ebdbb2',
    '--muted': '#928374'
  },
  nord: {
    '--bg': '#2e3440',
    '--surface': 'rgba(46, 52, 64, 0.85)',
    '--border': 'rgba(76, 86, 106, 0.2)',
    '--accent': '#88c0d0',
    '--accent-glow': 'rgba(136, 192, 208, 0.15)',
    '--accent2': '#81a1c1',
    '--text': '#eceff4',
    '--muted': '#4c566a'
  },
  one_dark: {
    '--bg': '#282c34',
    '--surface': 'rgba(40, 44, 52, 0.8)',
    '--border': 'rgba(92, 99, 112, 0.2)',
    '--accent': '#61afef',
    '--accent-glow': 'rgba(97, 175, 239, 0.15)',
    '--accent2': '#c678dd',
    '--text': '#abb2bf',
    '--muted': '#5c6370'
  },
  dracula: {
    '--bg': '#282a36',
    '--surface': 'rgba(40, 42, 54, 0.8)',
    '--border': 'rgba(68, 71, 90, 0.2)',
    '--accent': '#bd93f9',
    '--accent-glow': 'rgba(189, 147, 249, 0.15)',
    '--accent2': '#ff79c6',
    '--text': '#f8f8f2',
    '--muted': '#6272a4'
  },
  solarized_dark: {
    '--bg': '#002b36',
    '--surface': 'rgba(7, 54, 66, 0.8)',
    '--border': 'rgba(88, 110, 117, 0.2)',
    '--accent': '#2aa198',
    '--accent-glow': 'rgba(42, 161, 152, 0.15)',
    '--accent2': '#268bd2',
    '--text': '#839496',
    '--muted': '#586e75'
  },
  catppuccin_latte: {
    '--bg': '#eff1f5',
    '--surface': 'rgba(239, 241, 245, 0.85)',
    '--border': 'rgba(172, 176, 190, 0.2)',
    '--accent': '#1e66f5',
    '--accent-glow': 'rgba(30, 102, 245, 0.15)',
    '--accent2': '#ea76cb',
    '--text': '#4c4f69',
    '--muted': '#acb0be'
  },
  kanagawa: {
    '--bg': '#1f1f28',
    '--surface': 'rgba(26, 26, 36, 0.8)',
    '--border': 'rgba(114, 113, 105, 0.2)',
    '--accent': '#7e9cd8',
    '--accent-glow': 'rgba(126, 156, 216, 0.15)',
    '--accent2': '#957fb8',
    '--text': '#dcd7ba',
    '--muted': '#727169'
  },
  rose_pine: {
    '--bg': '#191724',
    '--surface': 'rgba(38, 35, 58, 0.8)',
    '--border': 'rgba(110, 106, 134, 0.2)',
    '--accent': '#c4a7e7',
    '--accent-glow': 'rgba(196, 167, 231, 0.15)',
    '--accent2': '#ebbcba',
    '--text': '#e0def4',
    '--muted': '#6e6a86'
  },
  everforest_dark: {
    '--bg': '#2d353b',
    '--surface': 'rgba(45, 53, 59, 0.85)',
    '--border': 'rgba(71, 82, 88, 0.2)',
    '--accent': '#a7c080',
    '--accent-glow': 'rgba(167, 192, 128, 0.15)',
    '--accent2': '#7fbbb3',
    '--text': '#d3c6aa',
    '--muted': '#475258'
  },
  aura: {
    '--bg': '#15141b',
    '--surface': 'rgba(21, 20, 27, 0.8)',
    '--border': 'rgba(77, 77, 77, 0.2)',
    '--accent': '#a277ff',
    '--accent-glow': 'rgba(162, 119, 255, 0.15)',
    '--accent2': '#f694ff',
    '--text': '#edecee',
    '--muted': '#4d4d4d'
  },
  monokai_pro: {
    '--bg': '#2d2a2e',
    '--surface': 'rgba(45, 42, 46, 0.85)',
    '--border': 'rgba(114, 110, 115, 0.2)',
    '--accent': '#ab9df2',
    '--accent-glow': 'rgba(171, 157, 242, 0.15)',
    '--accent2': '#fc9867',
    '--text': '#fcfcfa',
    '--muted': '#726e73'
  },
  poimandres: {
    '--bg': '#1b1e28',
    '--surface': 'rgba(23, 25, 34, 0.8)',
    '--border': 'rgba(48, 51, 64, 0.2)',
    '--accent': '#89ddff',
    '--accent-glow': 'rgba(137, 221, 255, 0.15)',
    '--accent2': '#5de4c7',
    '--text': '#a6accd',
    '--muted': '#303340'
  },
  nightfly: {
    '--bg': '#011627',
    '--surface': 'rgba(29, 59, 83, 0.75)',
    '--border': 'rgba(124, 143, 143, 0.2)',
    '--accent': '#82aaff',
    '--accent-glow': 'rgba(130, 170, 255, 0.15)',
    '--accent2': '#fc514e',
    '--text': '#acb4c2',
    '--muted': '#7c8f8f'
  }
};

function applyDashboardTheme(themeName) {
  if (!THEMES[themeName]) themeName = 'catppuccin_mocha';
  const theme = THEMES[themeName];
  const root = document.documentElement;
  for (const [key, value] of Object.entries(theme)) {
    root.style.setProperty(key, value);
  }
  document.body.style.background = `radial-gradient(circle at 50% 0%, ${theme['--accent-glow']} 0%, ${theme['--bg']} 100%)`;
}

function applyGlobalTheme(themeName) {
  if (!THEMES[themeName]) themeName = 'catppuccin_mocha';
  const theme = THEMES[themeName];
  const root = document.documentElement;
  for (const [key, value] of Object.entries(theme)) {
    root.style.setProperty(key, value);
  }
  
  document.body.style.background = `radial-gradient(circle at 50% 0%, ${theme['--accent-glow']} 0%, ${theme['--bg']} 100%)`;
  
  localStorage.setItem('active-theme', themeName);
  
  const themeSel = document.getElementById('global-theme-select');
  if (themeSel) {
    themeSel.value = themeName;
  }
  
  for (const id in terminalCards) {
    const card = terminalCards[id];
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'apply_theme', theme: themeName }, '*');
    }
  }
}

function manageAgent(id, action, nodeId) {
  fetch(`/api/agents/${id}/${action}?node=${encodeURIComponent(nodeId || 'local')}`, { method: 'POST' })
    .then(r => r.json())
    .then(data => {
      console.log('Agent action:', data);
      triggerAgentRefresh();
    })
    .catch(e => console.error('Agent action failed:', e));
}

function triggerAgentRefresh() {
  const refreshBtn = document.getElementById('btn-refresh-agents');
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.innerText = 'Refreshing...';
  }
  fetch('/api/agents')
    .then(res => res.json())
    .then(data => {
      if (data && data.agents) {
        renderAgents(data.agents);
      }
    })
    .catch(e => console.error('Failed to manually refresh agents:', e))
    .finally(() => {
      if (refreshBtn) {
        refreshBtn.disabled = false;
        refreshBtn.innerText = '🔄 Refresh';
      }
    });
}

function changeAgentLoopMode(agentId, loopMode, nodeId) {
  fetch(`/api/agents/${agentId}/loop-mode?node=${encodeURIComponent(nodeId || 'local')}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ loop_mode: loopMode })
  })
  .then(res => res.json())
  .then(data => {
    console.log('Agent loop mode updated:', data);
    triggerAgentRefresh();
  })
  .catch(e => console.error('Agent loop mode update failed:', e));
}

function sendActionToCard(cardId, action) {
  const iframe = document.getElementById(`card-iframe-${cardId}`);
  if (iframe && iframe.contentWindow) {
    iframe.contentWindow.postMessage({ type: 'send_action', action: action }, '*');
  }
}

let _lastAgents = [];
function formatUptime(seconds) {
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds/60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds/3600)}h ${Math.floor((seconds%3600)/60)}m`;
  return `${Math.floor(seconds/86400)}d ${Math.floor((seconds%86400)/3600)}h`;
}

function renderUptimeDashboard(nodesHealth) {
  const container = document.getElementById('uptime-dashboard-grid');
  if (!container) return;
  
  container.innerHTML = nodesHealth.map(node => {
    if (node.status === 'offline') {
      return `
        <div style="background: rgba(30,30,46,0.6); border: 1px solid rgba(239,68,68,0.3); border-radius: 6px; padding: 1rem;">
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 0.5rem;">
            <strong style="font-size: 1rem; color: #fca5a5;">${node.node_id.toUpperCase()}</strong>
            <span style="font-size: 0.7rem; background: rgba(239,68,68,0.2); color: #ef4444; padding: 0.1rem 0.4rem; border-radius: 10px;">OFFLINE</span>
          </div>
          <div style="font-size: 0.8rem; color: #94a3b8;">${node.error || 'Connection failed'}</div>
        </div>
      `;
    }
    
    // Status badges logic
    const services = node.services || {};
    const tmuxBadge = services.tmux ? '<span style="color: #10b981;">● Tmux</span>' : '<span style="color: #ef4444;">● Tmux</span>';
    const unixhubBadge = services.unixhub ? '<span style="color: #10b981;">● Unix Hub</span>' : '<span style="color: #ef4444;">● Unix Hub</span>';
    const audioBadge = services.audio ? '<span style="color: #10b981;">● Audio</span>' : '<span style="color: #f59e0b;">● Audio</span>';
    
    const memTotalMB = Math.round((node.mem_total || 0) / 1024);
    const memFreeMB = Math.round((node.mem_free || 0) / 1024);
    const memUsedMB = memTotalMB - memFreeMB;
    const memPercent = memTotalMB > 0 ? Math.round((memUsedMB / memTotalMB) * 100) : 0;
    
    const loadVal = (node.load && node.load[0]) ? node.load[0] : 0;
    const cpuPercent = Math.min(100, Math.round((loadVal / 4.0) * 100));
    const cpuColor = cpuPercent > 80 ? '#ef4444' : (cpuPercent > 50 ? '#f59e0b' : '#10b981');
    const waypipeBadge = (services.waypipe || services.gui) ? '<span style="color: #38bdf8;">● Waypipe</span>' : '<span style="color: #64748b;">● Waypipe</span>';
    
    return `
      <div style="background: rgba(30,30,46,0.6); border: 1px solid rgba(255,255,255,0.1); border-radius: 8px; padding: 1rem; display: flex; flex-direction: column; gap: 0.75rem;">
        <div style="display: flex; align-items: center; justify-content: space-between;">
          <strong style="font-size: 1rem; color: #e2e8f0; display: flex; align-items: center; gap: 0.4rem;">💻 ${node.node_id.toUpperCase()}</strong>
          <span style="font-size: 0.7rem; background: rgba(16,185,129,0.2); color: #10b981; border: 1px solid rgba(16,185,129,0.3); padding: 0.15rem 0.5rem; border-radius: 10px; font-weight: 600;">ONLINE</span>
        </div>
        
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 0.6rem; font-size: 0.8rem; color: #cbd5e1;">
          <div>
            <div style="color: #64748b; font-size: 0.7rem; text-transform: uppercase;">Uptime</div>
            <div style="font-weight: 600;">${formatUptime(node.uptime || 0)}</div>
          </div>
          <div>
            <div style="color: #64748b; font-size: 0.7rem; text-transform: uppercase;">Load Avg</div>
            <div style="font-weight: 600;">${loadStr}</div>
          </div>
          <div style="grid-column: span 2;">
            <div style="color: #64748b; font-size: 0.7rem; text-transform: uppercase; margin-bottom: 0.2rem;">CPU Load (${cpuPercent}%)</div>
            <div style="height: 5px; background: #1e1e2e; border-radius: 3px; overflow: hidden;">
              <div style="height: 100%; width: ${cpuPercent}%; background: ${cpuColor}; transition: width 0.3s ease;"></div>
            </div>
          </div>
          <div style="grid-column: span 2;">
            <div style="color: #64748b; font-size: 0.7rem; text-transform: uppercase; margin-bottom: 0.2rem;">Memory (${memUsedMB}MB / ${memTotalMB}MB)</div>
            <div style="height: 5px; background: #1e1e2e; border-radius: 3px; overflow: hidden;">
              <div style="height: 100%; width: ${memPercent}%; background: ${memPercent > 85 ? '#ef4444' : '#3b82f6'}; transition: width 0.3s ease;"></div>
            </div>
          </div>
        </div>
        
        <div style="border-top: 1px solid rgba(255,255,255,0.08); padding-top: 0.65rem; display: flex; flex-direction: column; gap: 0.5rem;">
          <div style="display: flex; gap: 0.6rem; font-size: 0.72rem; font-weight: 600;">
            ${tmuxBadge} ${unixhubBadge} ${audioBadge} ${waypipeBadge}
          </div>
          <div style="display: flex; gap: 0.35rem; flex-wrap: wrap;">
            <button onclick="attachToRemoteNode('${node.node_id}')" class="obsidian-btn" style="height: 26px; font-weight: 600; font-size: 0.7rem; background: rgba(59, 130, 246, 0.25); border-color: #3b82f6; color: #60a5fa; padding: 0 0.5rem; border-radius: 5px;">🔌 Attach</button>
            <button onclick="spawnNewSessionOnNode('${node.node_id}')" class="obsidian-btn" style="height: 26px; font-weight: 600; font-size: 0.7rem; background: rgba(16, 185, 129, 0.2); border-color: #10b981; color: #34d399; padding: 0 0.5rem; border-radius: 5px;">➕ New Session</button>
            <button onclick="attachShellToNode('${node.node_id}')" class="obsidian-btn" style="height: 26px; font-weight: 600; font-size: 0.7rem; background: rgba(168, 85, 247, 0.2); border-color: #a855f7; color: #c084fc; padding: 0 0.5rem; border-radius: 5px;">💻 Shell</button>
          </div>
        </div>
      </div>
    `;
  }).join('');
}
window.renderUptimeDashboard = renderUptimeDashboard;

async function spawnNewSessionOnNode(nodeId) {
  const sessName = prompt(`Enter new tmux session name for ${nodeId.toUpperCase()}:`, `sess_${Date.now().toString().slice(-4)}`);
  if (!sessName || !sessName.trim()) return;
  const btnWorkspace = document.getElementById('nav-btn-workspace');
  const panelWorkspace = document.getElementById('panel-workspace');
  if (typeof activateTab === 'function' && btnWorkspace && panelWorkspace) {
    activateTab(btnWorkspace, panelWorkspace);
  }
  await addTerminalCard(nodeId || 'local', 'default', sessName.trim());
  updateEmptyWorkspaceState(false);
}
window.spawnNewSessionOnNode = spawnNewSessionOnNode;

async function attachShellToNode(nodeId) {
  const btnWorkspace = document.getElementById('nav-btn-workspace');
  const panelWorkspace = document.getElementById('panel-workspace');
  if (typeof activateTab === 'function' && btnWorkspace && panelWorkspace) {
    activateTab(btnWorkspace, panelWorkspace);
  }
  await addTerminalCard(nodeId || 'local', 'default', 'shell');
  updateEmptyWorkspaceState(false);
}
window.attachShellToNode = attachShellToNode;

async function attachToRemoteNode(nodeId) {
  if (!nodeId) return;
  const btnWorkspace = document.getElementById('nav-btn-workspace');
  const panelWorkspace = document.getElementById('panel-workspace');
  if (typeof activateTab === 'function' && btnWorkspace && panelWorkspace) {
    activateTab(btnWorkspace, panelWorkspace);
  }
  await addTerminalCard(nodeId, 'default', 'main');
  updateEmptyWorkspaceState(false);
}

function renderAgents(agents) {
  if (agents) _lastAgents = agents;
  
  const nodeSel = document.getElementById('unified-node-select');
  const selectedNode = (nodeSel && nodeSel.value) ? nodeSel.value : 'all';
  const filtered = (selectedNode === 'all') 
    ? _lastAgents 
    : _lastAgents.filter(a => (a.node_id || 'local') === selectedNode);
  
  // 1. Render in main Agents Panel
  const container = document.getElementById('agents-container');
  if (container) {
    if (filtered.length === 0) {
      container.innerHTML = '<div style="color: var(--muted); font-size: 0.85rem;">No active agents found on this node.</div>';
    } else {
      container.innerHTML = filtered.map(ag => {
        let dotColor = '#9ca3af'; // idle (gray)
        if (ag.status === 'running') dotColor = '#10b981'; // green
        if (ag.status === 'paused') dotColor = '#f59e0b'; // yellow
        
        let logsHtml = '<div style="font-size: 0.75rem; color: #6b7280; font-style: italic;">No recent actions</div>';
        if (ag.recent_logs && ag.recent_logs.length > 0) {
          logsHtml = ag.recent_logs.map(l => {
            let text = `[${l.action}] ${l.command || ''}`;
            return `<div style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${text}</div>`;
          }).join('');
        }
        
        const isPaused = ag.status === 'paused';
        const statusBtn = isPaused ? 
          `<button onclick="manageAgent('${ag.id}', 'resume', '${ag.node_id}')" class="obsidian-btn" style="height: 24px; padding: 0 0.5rem; font-size: 0.7rem; background: rgba(16, 185, 129, 0.2); border-color: #10b981; color: #34d399;">Resume</button>` :
          `<button onclick="manageAgent('${ag.id}', 'pause', '${ag.node_id}')" class="obsidian-btn" style="height: 24px; padding: 0 0.5rem; font-size: 0.7rem; background: rgba(245, 158, 11, 0.2); border-color: #f59e0b; color: #fcd34d;">Pause</button>`;
        
        return `
          <div style="background: rgba(30,30,46,0.6); border: 1px solid rgba(255,255,255,0.1); border-radius: 6px; padding: 0.8rem;">
            <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 0.5rem; flex-wrap: wrap; gap: 0.4rem;">
              <div>
                <div style="display: flex; align-items: center; gap: 0.4rem;">
                  <div style="width: 8px; height: 8px; border-radius: 50%; background: ${dotColor}; box-shadow: 0 0 5px ${dotColor};"></div>
                  <strong style="font-size: 0.95rem; color: #e2e8f0;">${ag.name || ag.role}</strong>
                  ${ag.harness && ag.harness !== 'unknown' ? `<span style="font-size: 0.65rem; background: rgba(56,189,248,0.2); color: #38bdf8; border: 1px solid rgba(56,189,248,0.4); padding: 0.1rem 0.3rem; border-radius: 4px; text-transform: uppercase; font-weight: bold;">${ag.harness}</span>` : ''}
                </div>
                <div style="font-size: 0.7rem; color: #94a3b8; margin-top: 0.2rem;">ID: ${ag.id.substring(0,8)} | Phase: ${ag.phase}</div>
              </div>
              <div style="display: flex; gap: 0.35rem; flex-wrap: wrap;">
                <button onclick="attachTerminalToAgent('${ag.node_id}', '${ag.socket_name}', '${ag.session_name}')" class="obsidian-btn" style="height: 24px; padding: 0 0.5rem; font-size: 0.7rem; background: rgba(59, 130, 246, 0.2); border-color: #3b82f6; color: #60a5fa;">📺 Attach View</button>
                <button onclick="promptAgentInstruction('${ag.id}', '${ag.node_id}')" class="obsidian-btn" style="height: 24px; padding: 0 0.5rem; font-size: 0.7rem; background: rgba(168, 85, 247, 0.2); border-color: #a855f7; color: #c084fc;">💬 Prompt</button>
                ${statusBtn}
                <button onclick="manageAgent('${ag.id}', 'kill', '${ag.node_id}')" class="obsidian-btn" style="height: 24px; padding: 0 0.5rem; font-size: 0.7rem; background: rgba(239, 68, 68, 0.2); border-color: #ef4444; color: #fca5a5;">Kill</button>
              </div>
            </div>
            
            <div style="font-size: 0.7rem; color: #cbd5e1; margin-bottom: 0.6rem; padding: 0.3rem; background: rgba(0,0,0,0.3); border-radius: 4px; display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; flex-wrap: wrap;">
              <div>
                <strong>Loc:</strong> ${ag.socket_name} / ${ag.session_name} / pane ${ag.pane_id}
              </div>
              <div style="display: flex; align-items: center; gap: 0.3rem;">
                <strong>Mode:</strong>
                <select onchange="changeAgentLoopMode('${ag.id}', this.value, '${ag.node_id}')" class="obsidian-select" style="height: 20px; font-size: 0.65rem; padding: 0 0.25rem; line-height: 1; border-radius: 3px; background: rgba(0,0,0,0.5); border-color: rgba(255,255,255,0.15);">
                  <option value="manual" ${ag.loop_mode === 'manual' ? 'selected' : ''}>Manual</option>
                  <option value="supervised" ${ag.loop_mode === 'supervised' ? 'selected' : ''}>Supervised</option>
                  <option value="monitored" ${ag.loop_mode === 'monitored' ? 'selected' : ''}>Monitored</option>
                  <option value="full_auto" ${ag.loop_mode === 'full_auto' || ag.loop_mode === 'auto' ? 'selected' : ''}>Auto</option>
                </select>
              </div>
            </div>
            
            <div style="font-family: monospace; font-size: 0.7rem; color: #a6accd; background: #000; padding: 0.4rem; border-radius: 4px; border: 1px solid rgba(255,255,255,0.05); min-height: 40px; display: flex; flex-direction: column; justify-content: flex-end;">
              ${logsHtml}
            </div>
          </div>
        `;
      }).join('');
    }
  }

async function attachTerminalToAgent(nodeId, socketName, sessionName) {
  const btnWorkspace = document.getElementById('nav-btn-workspace');
  const panelWorkspace = document.getElementById('panel-workspace');
  if (typeof activateTab === 'function' && btnWorkspace && panelWorkspace) {
    activateTab(btnWorkspace, panelWorkspace);
  }
  await addTerminalCard(nodeId || 'local', socketName || 'lte', sessionName || 'main');
  updateEmptyWorkspaceState(false);
}
window.attachTerminalToAgent = attachTerminalToAgent;

async function promptAgentInstruction(agentId, nodeId) {
  const text = prompt(`Send instruction to subagent (${agentId.substring(0, 8)}):`);
  if (!text || !text.trim()) return;
  try {
    const resp = await fetch('/api/agents/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ agent_id: agentId, command: text.trim(), node_id: nodeId })
    });
    const res = await resp.json();
    alert(res.status === 'ok' ? 'Instruction sent to subagent!' : `Failed: ${res.message || 'Error'}`);
  } catch (err) {
    console.error(err);
    alert('Failed to send instruction to subagent.');
  }
}
window.promptAgentInstruction = promptAgentInstruction;
  
  // 2. Render in Workspace Right Sidebar
  const sidebarContainer = document.getElementById('agents-container-sidebar');
  if (sidebarContainer) {
    if (filtered.length === 0) {
      sidebarContainer.innerHTML = '<div style="color: var(--muted); font-size: 0.85rem; font-style: italic;">No active agents.</div>';
    } else {
      sidebarContainer.innerHTML = filtered.map(ag => {
        let dotColor = '#9ca3af'; // idle
        if (ag.status === 'running') dotColor = '#10b981'; // green
        if (ag.status === 'paused') dotColor = '#f59e0b'; // yellow
        
        let logsHtml = '<div style="font-size: 0.65rem; color: #6b7280; font-style: italic;">No recent actions</div>';
        if (ag.recent_logs && ag.recent_logs.length > 0) {
          const lastLog = ag.recent_logs[ag.recent_logs.length - 1];
          let logText = `[${lastLog.action}] ${lastLog.command || ''}`;
          logsHtml = `<div style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; direction: rtl; text-align: left;">${logText}</div>`;
        }
        
        const isPaused = ag.status === 'paused';
        const statusBtn = isPaused ? 
          `<button onclick="manageAgent('${ag.id}', 'resume', '${ag.node_id}')" class="premium-btn" style="height: 22px; padding: 0 0.4rem; font-size: 0.65rem; background: rgba(16, 185, 129, 0.15); border-color: rgba(16, 185, 129, 0.3); color: #34d399;">Resume</button>` :
          `<button onclick="manageAgent('${ag.id}', 'pause', '${ag.node_id}')" class="premium-btn" style="height: 22px; padding: 0 0.4rem; font-size: 0.65rem; background: rgba(245, 158, 11, 0.15); border-color: rgba(245, 158, 11, 0.3); color: #fcd34d;">Pause</button>`;
        
        const isSelected = window.selectedAgentId === ag.id;
        const borderStyle = isSelected ? 'border: 1px solid #89b4fa; background: rgba(137, 180, 250, 0.05);' : 'border: 1px solid rgba(255,255,255,0.06); background: rgba(255, 255, 255, 0.02);';

        return `
          <div class="agent-sidebar-card" data-agent-id="${ag.id}" onclick="selectAgentForChat('${ag.id}', '${ag.name || ag.role}', '${ag.node_id}')" style="cursor: pointer; border-radius: 8px; padding: 0.6rem; display: flex; flex-direction: column; gap: 0.4rem; transition: all 0.2s ease; ${borderStyle}">
            <div style="display: flex; justify-content: space-between; align-items: center;" onclick="event.stopPropagation()">
              <div style="display: flex; align-items: center; gap: 0.3rem; min-width: 0;">
                <div style="width: 6px; height: 6px; border-radius: 50%; background: ${dotColor}; box-shadow: 0 0 4px ${dotColor}; flex-shrink: 0;"></div>
                <span style="font-size: 0.8rem; color: #fff; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${ag.name || ag.role}</span>
              </div>
              <div style="display: flex; gap: 0.3rem;">
                ${statusBtn}
                <button onclick="manageAgent('${ag.id}', 'kill', '${ag.node_id}')" class="premium-btn" style="height: 22px; padding: 0 0.4rem; font-size: 0.65rem; background: rgba(239, 68, 68, 0.15); border-color: rgba(239, 68, 68, 0.3); color: #fca5a5;">Kill</button>
              </div>
            </div>
            
            <div style="font-size: 0.65rem; color: rgba(255,255,255,0.6); display: flex; justify-content: space-between; align-items: center; background: rgba(0,0,0,0.2); padding: 0.2rem 0.4rem; border-radius: 4px;" onclick="event.stopPropagation()">
              <span>pane ${ag.pane_id}</span>
              <select onchange="changeAgentLoopMode('${ag.id}', this.value, '${ag.node_id}')" class="premium-select" style="height: 18px; font-size: 0.65rem; padding: 0 0.25rem; line-height: 1; background: transparent; border-color: rgba(255,255,255,0.1);">
                <option value="manual" ${ag.loop_mode === 'manual' ? 'selected' : ''}>Manual</option>
                <option value="supervised" ${ag.loop_mode === 'supervised' ? 'selected' : ''}>Supervised</option>
                <option value="monitored" ${ag.loop_mode === 'monitored' ? 'selected' : ''}>Monitored</option>
                <option value="full_auto" ${ag.loop_mode === 'full_auto' || ag.loop_mode === 'auto' ? 'selected' : ''}>Auto</option>
              </select>
            </div>
            
            <div style="font-family: monospace; font-size: 0.65rem; color: #a6accd; background: rgba(0,0,0,0.4); padding: 0.3rem; border-radius: 4px; border: 1px solid rgba(255,255,255,0.03); min-height: 24px; max-height: 36px; overflow: hidden;" onclick="event.stopPropagation()">
              ${logsHtml}
            </div>
          </div>
        `;
      }).join('');
    }
  }

  // Check selected agent status
  if (window.selectedAgentId) {
    const activeSelected = filtered.find(a => a.id === window.selectedAgentId);
    if (!activeSelected || activeSelected.status === 'dead') {
      if (typeof window.handleSelectedAgentDied === 'function') {
        window.handleSelectedAgentDied();
      }
    } else {
      // Ensure input & send button are active
      const inputEl = document.getElementById('agent-chat-input');
      const sendBtn = document.getElementById('btn-send-agent-chat');
      if (inputEl) inputEl.disabled = false;
      if (sendBtn) sendBtn.disabled = false;

      // Update header with paused badge if paused
      const chatName = document.getElementById('chat-agent-name');
      if (chatName) {
        let badgeHtml = '';
        if (activeSelected.status === 'paused') {
          badgeHtml = ' <span style="font-size: 0.65rem; background: rgba(245, 158, 11, 0.2); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); padding: 0.1rem 0.3rem; border-radius: 4px; font-weight: bold; margin-left: 0.4rem;">PAUSED</span>';
        }
        chatName.innerHTML = `🤖 CHAT: ${(activeSelected.name || activeSelected.role).toUpperCase()}${badgeHtml}`;
      }
    }
  }
}

let portalWs = null;
function initPortalSync() {
  if (portalWs) return;
  const wsProto = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
  const wsUrl = `${wsProto}${window.location.host}/ws/portal`;
  
  console.log(`Connecting to portal WebSocket at ${wsUrl}`);
  portalWs = new WebSocket(wsUrl);
  
  portalWs.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data.event === 'theme_updated' && data.theme) {
        console.log(`Received remote theme update: ${data.theme}`);
        applyGlobalTheme(data.theme);
      } else if (data.event === 'agents_update' && data.data) {
        renderAgents(data.data);
      } else if (data.event === 'uptime_update' && data.data) {
        renderUptimeDashboard(data.data);
      }
    } catch (e) {
      console.warn("Failed to process portal sync message:", e);
    }
  };
  
  portalWs.onclose = () => {
    console.warn("Portal sync WebSocket closed. Reconnecting in 5 seconds...");
    portalWs = null;
    setTimeout(initPortalSync, 5000);
  };
  
  portalWs.onerror = (err) => {
    console.error("Portal sync WebSocket error:", err);
  };
}

// Ensure agents re-render if node is changed
document.addEventListener('DOMContentLoaded', () => {
  const nodeSel = document.getElementById('unified-node-select');
  if (nodeSel) {
    nodeSel.addEventListener('change', () => renderAgents());
  }
});

function sendThemeUpdate(themeName) {
  if (portalWs && portalWs.readyState === WebSocket.OPEN) {
    portalWs.send(JSON.stringify({ event: 'theme_updated', theme: themeName }));
  }
}

async function populateGlobalNodeDropdown() {
  try {
    const res = await fetch('/api/tmux/nodes');
    const nodesData = await res.json();
    const nodeSel = document.getElementById('unified-node-select');
    if (nodeSel && nodesData.nodes) {
      if (nodeSel.options.length === 0) {
        let optionsHTML = ['<option value="all">🌐 All Devices (Swarm)</option>'].concat(nodesData.nodes.map(n => `<option value="${n.node_id === 'local' ? '' : n.node_id}">${n.name}</option>`));
        nodeSel.innerHTML = optionsHTML.join('');
        nodeSel.value = 'all'; // default to all multi-device swarm overview
      }
    }
  } catch (e) {
    console.error("Failed to populate global node dropdown", e);
  }
}

async function initTerminal() {
  const savedTheme = localStorage.getItem('active-theme') || 'catppuccin_mocha';
  applyGlobalTheme(savedTheme);
  initPortalSync();
  populateGlobalNodeDropdown();
  
  const themeSel = document.getElementById('global-theme-select');
  if (themeSel) {
    themeSel.value = savedTheme;
    themeSel.onchange = () => {
      const newTheme = themeSel.value;
      if (activeCardId !== null && terminalCards[activeCardId]) {
        const card = terminalCards[activeCardId];
        
        // Remove old theme class
        if (card.theme) {
          card.element.classList.remove(`theme-${card.theme}`);
        }
        
        card.theme = newTheme;
        card.element.classList.add(`theme-${newTheme}`);
        
        // Post theme update message to active iframe (no reload!)
        if (card.iframe && card.iframe.contentWindow) {
          card.iframe.contentWindow.postMessage({ type: 'apply_theme', theme: newTheme }, '*');
        }
        
        // Save the theme mapping following hierarchical rule scopes
        const connKey = `conn:${card.node || ''}:${card.socket || ''}:${card.session || ''}`;
        const sessKey = `session:${card.session || ''}`;
        const nodeKey = `node:${card.node || ''}`;
        const cardKey = `card-${card.id}`;
        
        try {
          const mapping = JSON.parse(localStorage.getItem('viewport-themes') || '{}');
          if (card.session && mapping[sessKey]) {
            mapping[sessKey] = newTheme;
          } else if (card.node && mapping[nodeKey]) {
            mapping[nodeKey] = newTheme;
          } else if (mapping[cardKey]) {
            mapping[cardKey] = newTheme;
          } else {
            mapping[connKey] = newTheme;
          }
          localStorage.setItem('viewport-themes', JSON.stringify(mapping));
        } catch (e) {}
        
        // Update root active-theme and dashboard theme
        localStorage.setItem('active-theme', newTheme);
        applyDashboardTheme(newTheme);
        saveViewportStack();
      } else {
        applyGlobalTheme(newTheme);
        sendThemeUpdate(newTheme);
      }
    };
  }

  const btnAdd = document.getElementById('btn-add-terminal');
  if (btnAdd) {
    btnAdd.onclick = () => {
      addTerminalCard();
    };
  }

  const selectPreset = document.getElementById('preset-layout-select');
  if (selectPreset) {
    selectPreset.onchange = (e) => {
      const layout = e.target.value;
      if (!layout) return;
      
      const nodeSel = document.getElementById('unified-node-select');
      const node = nodeSel ? nodeSel.value : 'local';
      
      const socketSel = document.getElementById('unified-socket-select');
  const sessionSel = document.getElementById('unified-session-select');
      const sessionVal = sessionSel ? sessionSel.value : '';
      let session = '';
      let socket = 'default';
      if (sessionVal) {
        const parts = sessionVal.split(':');
        session = parts[0];
        if (parts.length > 1) socket = parts[1];
      }
      
      if (!session) {
        alert('Please select a Tmux Session first.');
        selectPreset.value = '';
        return;
      }
      
      fetch('/api/tmux/apply-preset-layout', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ layout, session, socket, node })
      })
      .then(res => res.json())
      .then(data => {
        if (data.status === 'ok') {
          console.log(`Preset layout "${layout}" applied successfully`);
          const container = document.getElementById('terminal-stack-container');
          if (layout === 'Grid') {
            container.classList.add('grid-mode');
          } else {
            container.classList.remove('grid-mode');
          }
          setTimeout(() => fitAllTerminals(), 100);
        } else {
          alert('Error applying layout: ' + data.message);
        }
        selectPreset.value = '';
      })
      .catch(err => {
        console.error(err);
        selectPreset.value = '';
      });
    };
  }

  const saveBtn = document.getElementById('btn-save-profile');
  const loadBtn = document.getElementById('btn-load-profile');
  
  if (saveBtn) {
    saveBtn.onclick = () => {
      const profileSel = document.getElementById('unified-profile-select');
      const defaultProfile = profileSel ? profileSel.value : 'default';
      const profileName = prompt('Enter workspace profile name to save:', defaultProfile);
      if (!profileName) return;
      
      const nodeSel = document.getElementById('unified-node-select');
      const node = nodeSel ? nodeSel.value : 'local';
      
      const socketSel = document.getElementById('unified-socket-select');
  const sessionSel = document.getElementById('unified-session-select');
      const sessionVal = sessionSel ? sessionSel.value : '';
      let socket = 'default';
      if (sessionVal) {
        const parts = sessionVal.split(':');
        if (parts.length > 1) socket = parts[1];
      }
      
      fetch('/api/tmux/save-profile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile: profileName, node, socket })
      })
      .then(res => res.json())
      .then(data => {
        if (data.status === 'ok') {
          alert('Profile saved successfully');
          if (typeof loadTmuxSessions === 'function') loadTmuxSessions();
        } else {
          alert('Error saving profile: ' + data.message);
        }
      })
      .catch(err => console.error(err));
    };
  }
  
  if (loadBtn) {
    loadBtn.onclick = () => {
      const profileSel = document.getElementById('unified-profile-select');
      if (!profileSel || !profileSel.value) {
        alert('No profile selected to load.');
        return;
      }
      const profileName = profileSel.value;
      if (!confirm(`Are you sure you want to load profile "${profileName}"?`)) return;
      
      const nodeSel = document.getElementById('unified-node-select');
      const node = nodeSel ? nodeSel.value : 'local';
      
      const socketSel = document.getElementById('unified-socket-select');
  const sessionSel = document.getElementById('unified-session-select');
      const sessionVal = sessionSel ? sessionSel.value : '';
      let socket = 'default';
      if (sessionVal) {
        const parts = sessionVal.split(':');
        if (parts.length > 1) socket = parts[1];
      }
      
      fetch('/api/tmux/load-profile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile: profileName, node, socket })
      })
      .then(res => res.json())
      .then(data => {
        if (data.status === 'ok') {
          alert('Profile loaded successfully');
          if (typeof loadTmuxSessions === 'function') loadTmuxSessions();
        } else {
          alert('Error loading profile: ' + data.message);
        }
      })
      .catch(err => console.error(err));
    };
  }
  
  const btnGlobalKb = document.getElementById('btn-global-keyboard');
  if (btnGlobalKb) {
    btnGlobalKb.onclick = (e) => {
      e.stopPropagation();
      if (activeCardId && terminalCards[activeCardId]) {
        const card = terminalCards[activeCardId];
        if (card.iframe && card.iframe.contentWindow) {
          card.iframe.contentWindow.postMessage({ type: 'toggle_keyboard' }, '*');
        }
      }
    };
  }
  
  const urlParams = new URLSearchParams(window.location.search);
  const initialNode = urlParams.get('node') || '';
  const initialSocket = urlParams.get('socket') || '';
  const initialSession = urlParams.get('session') || '';
  
  // Try to restore saved multi-viewport stack & layout configuration
  let savedStack = null;
  let savedActiveProfile = null;
  try {
    savedStack = JSON.parse(localStorage.getItem('viewport-stack') || 'null');
    savedActiveProfile = JSON.parse(localStorage.getItem('workspace-profile-active') || 'null');
  } catch (e) {}
  
  if (savedActiveProfile && savedActiveProfile.cols) {
    const stackContainer = document.getElementById('terminal-stack-container');
    if (stackContainer) {
      stackContainer.classList.remove('columns-1', 'columns-2', 'columns-3');
      stackContainer.classList.add(`columns-${savedActiveProfile.cols}`);
    }
  }

  if (savedStack && savedStack.length > 0 && !initialNode && !initialSocket && !initialSession) {
    for (const item of savedStack) {
      await addTerminalCard(item.node, item.socket, item.session, item.theme);
    }
  } else {
    await addTerminalCard(initialNode, initialSocket, initialSession);
  }
  updateEmptyWorkspaceState(Object.keys(terminalCards).length === 0);
}

window.addEventListener('message', (e) => {
  if (e.data) {
    if (e.data.type === 'terminal_focused') {
      for (const id in terminalCards) {
        const card = terminalCards[id];
        if (card.iframe.contentWindow === e.source) {
          setActiveCard(Number(id));
          break;
        }
      }
    } else if (e.data.type === 'close_card') {
      for (const id in terminalCards) {
        const card = terminalCards[id];
        if (card.iframe.contentWindow === e.source) {
          removeTerminalCard(Number(id));
          break;
        }
      }
    } else if (e.data.type === 'terminal_status') {
      for (const id in terminalCards) {
        const card = terminalCards[id];
        if (card.iframe.contentWindow === e.source) {
          card.status = e.data.status;
          if (card.status === 'connected') {
            card.dot.classList.add('connected');
          } else {
            card.dot.classList.remove('connected');
          }
          break;
        }
      }
    } else if (e.data.type === 'terminal_resize') {
      for (const id in terminalCards) {
        const card = terminalCards[id];
        if (card.iframe.contentWindow === e.source) {
          if (document.fullscreenElement === card.iframe || card.element.classList.contains('fullscreen-card') || card.isPip) {
            break;
          }
          const iframeContainer = card.iframe.parentElement;
          if (iframeContainer && !iframeContainer.dataset.userResized && window.innerWidth > 768) {
            iframeContainer.style.setProperty('height', '640px', 'important');
          }
          break;
        }
      }
    } else if (e.data.type === 'terminal_keypress') {
      console.log("Parent received keypress. Sync enabled:", window.paneSyncEnabled, "Key:", e.data.key);
      if (window.paneSyncEnabled) {
        Object.values(terminalCards).forEach(card => {
          if (card.iframe && card.iframe.contentWindow && card.iframe.contentWindow !== e.source) {
            console.log("Parent broadcasting key to card:", card.id);
            card.iframe.contentWindow.postMessage({ type: 'send_key', key: e.data.key }, '*');
          }
        });
      }
    } else if (e.data.type === 'keyboard_state') {
      const btnGlobalKb = document.getElementById('btn-global-keyboard');
      if (btnGlobalKb) {
        if (activeCardId && terminalCards[activeCardId] && terminalCards[activeCardId].iframe.contentWindow === e.source) {
          if (e.data.active) {
            btnGlobalKb.classList.add('active-state');
          } else {
            btnGlobalKb.classList.remove('active-state');
          }
        }
      }
    }
  }
});

// Workspace Workspace Tabs Controls
const btnTabTerminal = document.getElementById('btn-tab-terminal');
const btnTabGui = document.getElementById('btn-tab-gui');
const tabContentTerminal = document.getElementById('tab-content-terminal');
const tabContentGui = document.getElementById('tab-content-gui');
const vncTouchModeWrap = document.getElementById('vnc-touch-mode-wrap');

if (btnTabTerminal) btnTabTerminal.onclick = () => {
  btnTabTerminal.classList.add('active-state');
  btnTabGui.classList.remove('active-state');
  tabContentTerminal.style.display = 'flex';
  tabContentGui.style.display = 'none';
  vncTouchModeWrap.style.display = 'none';
  if (activeCardId && terminalCards[activeCardId]) {
    const card = terminalCards[activeCardId];
    if (card.iframe) card.iframe.focus();
  }
  if (typeof fitAllTerminals === 'function') {
    fitAllTerminals();
  }
};

if (btnTabGui) btnTabGui.onclick = () => {
  btnTabGui.classList.add('active-state');
  btnTabTerminal.classList.remove('active-state');
  tabContentTerminal.style.display = 'none';
  tabContentGui.style.display = 'flex';
  vncTouchModeWrap.style.display = 'flex';
  if (!guac) document.getElementById('gui-launch-input').focus();
};

document.getElementById('btn-gui-launch').onclick = () => {
  const cmd = document.getElementById('gui-launch-input').value.trim();
  if (cmd) startGuiSession(cmd);
};

document.getElementById('btn-gui-stop').onclick = async () => {
  if (activeGuiDisplay) {
    await fetch('/api/gui/stop', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display: activeGuiDisplay, node_id: typeof activeGuiNode !== 'undefined' ? activeGuiNode : '' })
    });
    if (guac) { guac.disconnect(); guac = null; }
    guacDisplay.innerHTML = '';
    activeGuiDisplay = null;
    if (typeof activeGuiNode !== 'undefined') activeGuiNode = null;
    activeGuiCommand = '';
    document.getElementById('gui-loading').style.display = 'none';
  }
};

// Resizing & Orientation events logic
let resizeTimeout;
function adjustLayoutForViewport() {
  const visibleHeight = window.visualViewport ? window.visualViewport.height : window.innerHeight;
  const totalHeight = window.innerHeight;
  const isLandscape = window.innerWidth > totalHeight;
  const isKeyboardOpen = window.visualViewport ? (visibleHeight < totalHeight * 0.85) : false;

  const headerEl = document.querySelector('header');
  const navEl = document.querySelector('.bottom-nav');
  const layoutEl = document.querySelector('.app-layout');
  const tabTerminal = document.getElementById('tab-content-terminal');
  const tabGui = document.getElementById('tab-content-gui');
  const guiContainer = document.getElementById('gui-display-container');
  
  if (panelWorkspace.classList.contains('active')) {
    // Lock body height and overflow to prevent double scrollbars on workspace
    document.body.style.height = '100dvh';
    document.body.style.overflow = 'hidden';
    
    // Constrain the app-layout to exactly fit the screen height and prevent container stretching
    if (layoutEl) {
      layoutEl.style.height = '100dvh';
      layoutEl.style.overflow = 'hidden';
    }
    
    // Make panel workspace and its sub-elements stretch vertically
    panelWorkspace.style.flex = '1';
    panelWorkspace.style.minHeight = '0';
    panelWorkspace.style.display = 'flex';
    panelWorkspace.style.flexDirection = 'column';
    panelWorkspace.style.overflow = 'hidden';
    
    const termCard = document.getElementById('terminal-card');
    if (termCard) {
      termCard.style.display = 'flex';
      termCard.style.flexDirection = 'column';
      termCard.style.flex = '1';
      termCard.style.minHeight = '0';
    }
    const containerWrap = document.getElementById('terminal-container-wrap');
    if (containerWrap) {
      containerWrap.style.display = 'flex';
      containerWrap.style.flexDirection = 'column';
      containerWrap.style.flex = '1';
      containerWrap.style.minHeight = '0';
    }
    if (guiContainer) {
      guiContainer.style.flex = '1';
      guiContainer.style.minHeight = '0';
    }

    if (isKeyboardOpen) {
      document.body.classList.add('keyboard-open');
      if (headerEl) headerEl.style.display = 'none';
      if (navEl) navEl.style.display = 'none';
      if (layoutEl) {
        layoutEl.style.padding = '0.25rem 0.25rem 0px 0.25rem';
        layoutEl.style.height = `${visibleHeight}px`;
        layoutEl.style.flex = 'none';
      }
      
      const targetHeight = Math.max(140, visibleHeight - 30);
      if (tabTerminal) {
        tabTerminal.style.height = `${targetHeight}px`;
        tabTerminal.style.flex = 'none';
        tabTerminal.style.minHeight = '0';
      }
      if (tabGui) {
        tabGui.style.height = `${targetHeight}px`;
        tabGui.style.flex = 'none';
        tabGui.style.minHeight = '0';
      }
    } else {
      document.body.classList.remove('keyboard-open');
      if (layoutEl) {
        layoutEl.style.height = '100dvh';
        layoutEl.style.flex = '1';
      }
      if (isLandscape) {
        document.body.classList.add('landscape-mode');
        if (headerEl) headerEl.style.display = 'flex';
        if (navEl) navEl.style.display = 'flex';
        if (layoutEl) layoutEl.style.padding = '0.25rem 0.4rem 56px 0.4rem';
        if (tabTerminal) {
          tabTerminal.style.height = '100%';
          tabTerminal.style.flex = '1';
          tabTerminal.style.minHeight = '0';
        }
        if (tabGui) {
          tabGui.style.height = '100%';
          tabGui.style.flex = '1';
          tabGui.style.minHeight = '0';
        }
      } else {
        document.body.classList.remove('landscape-mode');
        if (headerEl) headerEl.style.display = 'flex';
        if (navEl) navEl.style.display = 'flex';
        // 72px padding-bottom ensures clear spacing above the 64px bottom-nav bar
        if (layoutEl) layoutEl.style.padding = '0.5rem 0.5rem 72px 0.5rem';
        if (tabTerminal) {
          tabTerminal.style.height = '100%';
          tabTerminal.style.flex = '1';
          tabTerminal.style.minHeight = '0';
        }
        if (tabGui) {
          tabGui.style.height = '100%';
          tabGui.style.flex = '1';
          tabGui.style.minHeight = '0';
        }
      }
    }
  } else {
    // Restore default body/layout styles when active panel is not the terminal workspace
    document.body.classList.remove('keyboard-open');
    document.body.classList.remove('landscape-mode');
    document.body.style.height = '';
    document.body.style.overflow = '';
    if (layoutEl) {
      layoutEl.style.height = '';
      layoutEl.style.overflow = '';
    }
    
    panelWorkspace.style.flex = '';
    panelWorkspace.style.minHeight = '';
    panelWorkspace.style.display = '';
    panelWorkspace.style.flexDirection = '';
    panelWorkspace.style.overflow = '';
    
    const termCard = document.getElementById('terminal-card');
    if (termCard) {
      termCard.style.display = '';
      termCard.style.flexDirection = '';
      termCard.style.flex = '';
      termCard.style.minHeight = '';
    }
    const containerWrap = document.getElementById('terminal-container-wrap');
    if (containerWrap) {
      containerWrap.style.display = '';
      containerWrap.style.flexDirection = '';
      containerWrap.style.flex = '';
      containerWrap.style.minHeight = '';
    }
    if (guiContainer) {
      guiContainer.style.flex = '';
      guiContainer.style.minHeight = '';
    }
    
    if (tabTerminal) {
      tabTerminal.style.height = '';
      tabTerminal.style.flex = '';
      tabTerminal.style.minHeight = '';
    }
    if (tabGui) {
      tabGui.style.height = '';
      tabGui.style.flex = '';
      tabGui.style.minHeight = '';
    }
    
    if (isLandscape) {
      if (headerEl) headerEl.style.display = 'none';
      if (navEl) navEl.style.display = 'flex';
      if (layoutEl) {
        layoutEl.style.padding = '0.25rem 0.4rem 56px 0.4rem';
        layoutEl.style.height = '';
        layoutEl.style.flex = '1';
      }
    } else {
      if (headerEl) headerEl.style.display = 'flex';
      if (navEl) navEl.style.display = 'flex';
      if (layoutEl) {
        layoutEl.style.padding = '1rem 0.85rem 80px 0.85rem';
        layoutEl.style.height = '';
        layoutEl.style.flex = '1';
      }
    }
  }
  
  if (typeof fitAllTerminals === 'function') {
    fitAllTerminals();
  }
}

function updateNavControlsVisibility() {
  const navControls = document.getElementById('terminal-nav-controls');
  if (navControls) {
    navControls.style.display = 'flex';
  }
}

function initScrollJoystick() {
  const joystick = document.getElementById('scroll-joystick');
  const knob = document.getElementById('scroll-joystick-knob');
  const scrollContainer = document.getElementById('tab-content-terminal');
  
  if (joystick && knob && scrollContainer) {
    let startY = 0;
    let isDragging = false;
    let joystickAnimationId = null;
    let scrollVelocity = 0;
    
    const dragMaxDistance = 20; // Smooth drag range (20px)
    const knobMaxDistance = 8;  // Visual knob range (8px)
    
    function updateScroll() {
      if (isDragging) {
        if (scrollVelocity !== 0) {
          scrollContainer.scrollTop += scrollVelocity;
        }
        joystickAnimationId = requestAnimationFrame(updateScroll);
      }
    }
    
    function handleStart(e) {
      e.preventDefault();
      isDragging = true;
      knob.style.transition = 'none';
      knob.style.cursor = 'grabbing';
      const touch = e.touches ? e.touches[0] : e;
      startY = touch.clientY;
      
      cancelAnimationFrame(joystickAnimationId);
      joystickAnimationId = requestAnimationFrame(updateScroll);
    }
    
    function handleMove(e) {
      if (!isDragging) return;
      e.preventDefault();
      
      const touch = e.touches ? e.touches[0] : e;
      const deltaY = touch.clientY - startY;
      
      let visualY = Math.min(Math.max(deltaY, -knobMaxDistance), knobMaxDistance);
      knob.style.transform = `translateY(${visualY}px)`;
      
      let dragY = Math.min(Math.max(deltaY, -dragMaxDistance), dragMaxDistance);
      const ratio = dragY / dragMaxDistance; // -1 to 1
      
      scrollVelocity = ratio * ratio * ratio * 16; // cubic curve
      if (Math.abs(ratio) > 0) {
        scrollVelocity += ratio * 3; // linear speed
      }
    }
    
    function handleEnd(e) {
      if (!isDragging) return;
      isDragging = false;
      scrollVelocity = 0;
      cancelAnimationFrame(joystickAnimationId);
      
      knob.style.transition = 'transform 0.15s cubic-bezier(0.175, 0.885, 0.32, 1.275)';
      knob.style.transform = 'translateY(0px)';
      knob.style.cursor = 'grab';
    }
    
    // Bind touch events directly to joystick to ensure non-passive tracking works
    joystick.addEventListener('touchstart', handleStart, { passive: false });
    joystick.addEventListener('touchmove', handleMove, { passive: false });
    joystick.addEventListener('touchend', handleEnd);
    joystick.addEventListener('touchcancel', handleEnd);
    
    // Bind mouse events with document tracking to catch off-element movement
    joystick.addEventListener('mousedown', handleStart);
    document.addEventListener('mousemove', handleMove);
    document.addEventListener('mouseup', handleEnd);
  }
  
  // Connect Prev/Next buttons
  const btnPrev = document.getElementById('btn-prev-terminal');
  const btnNext = document.getElementById('btn-next-terminal');
  
  if (btnPrev) {
    btnPrev.onclick = (e) => {
      e.stopPropagation();
      focusPrevCard();
    };
  }
  
  if (btnNext) {
    btnNext.onclick = (e) => {
      e.stopPropagation();
      focusNextCard();
    };
  }
}

function initPaneScrollJoystick() {
  const joystick = document.getElementById('pane-scroll-joystick');
  const knob = document.getElementById('pane-scroll-joystick-knob');
  
  if (joystick && knob) {
    let startY = 0;
    let isDragging = false;
    let joystickAnimationId = null;
    let scrollVelocity = 0;
    let accumulation = 0;
    
    const dragMaxDistance = 20; // Smooth drag range (20px)
    const knobMaxDistance = 8;  // Visual knob range (8px)
    
    function updateScroll() {
      if (isDragging) {
        if (scrollVelocity !== 0) {
          accumulation += scrollVelocity;
          if (Math.abs(accumulation) >= 1) {
            const steps = Math.floor(Math.abs(accumulation));
            const direction = accumulation > 0 ? 'down' : 'up';
            
            const card = (typeof activeCardId !== 'undefined' && activeCardId) ? terminalCards[activeCardId] : null;
            if (card && card.iframe && card.iframe.contentWindow) {
              for (let i = 0; i < steps; i++) {
                card.iframe.contentWindow.postMessage({ type: 'scroll_pane', direction: direction }, '*');
              }
            }
            accumulation = accumulation - (Math.sign(accumulation) * steps);
          }
        }
        joystickAnimationId = requestAnimationFrame(updateScroll);
      }
    }
    
    function handleStart(e) {
      e.preventDefault();
      isDragging = true;
      knob.style.transition = 'none';
      knob.style.cursor = 'grabbing';
      const touch = e.touches ? e.touches[0] : e;
      startY = touch.clientY;
      accumulation = 0;
      
      cancelAnimationFrame(joystickAnimationId);
      joystickAnimationId = requestAnimationFrame(updateScroll);
    }
    
    function handleMove(e) {
      if (!isDragging) return;
      e.preventDefault();
      
      const touch = e.touches ? e.touches[0] : e;
      const deltaY = touch.clientY - startY;
      
      let visualY = Math.min(Math.max(deltaY, -knobMaxDistance), knobMaxDistance);
      knob.style.transform = `translateY(${visualY}px)`;
      
      let dragY = Math.min(Math.max(deltaY, -dragMaxDistance), dragMaxDistance);
      const ratio = dragY / dragMaxDistance; // -1 to 1
      
      // Calculate velocity in terminal lines per frame
      let rawVelocity = ratio * ratio * ratio * 16;
      if (Math.abs(ratio) > 0) {
        rawVelocity += ratio * 3;
      }
      scrollVelocity = rawVelocity * 0.01; // Scaled down for lines
    }
    
    function handleEnd(e) {
      if (!isDragging) return;
      isDragging = false;
      scrollVelocity = 0;
      accumulation = 0;
      cancelAnimationFrame(joystickAnimationId);
      
      knob.style.transition = 'transform 0.15s cubic-bezier(0.175, 0.885, 0.32, 1.275)';
      knob.style.transform = 'translateY(0px)';
      knob.style.cursor = 'grab';
    }
    
    joystick.addEventListener('touchstart', handleStart, { passive: false });
    joystick.addEventListener('touchmove', handleMove, { passive: false });
    joystick.addEventListener('touchend', handleEnd);
    joystick.addEventListener('touchcancel', handleEnd);
    
    joystick.addEventListener('mousedown', handleStart);
    document.addEventListener('mousemove', handleMove);
    document.addEventListener('mouseup', handleEnd);
  }
}

function focusNextCard() {
  const cardIds = Object.keys(terminalCards).map(Number);
  if (cardIds.length <= 1) return;
  
  let currentIndex = cardIds.indexOf(activeCardId);
  let nextIndex = currentIndex + 1;
  if (nextIndex >= cardIds.length) nextIndex = 0; // Wrap around
  
  const nextCardId = cardIds[nextIndex];
  setActiveCard(nextCardId);
  
  const card = terminalCards[nextCardId];
  if (card && card.element) {
    card.element.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
}

function focusPrevCard() {
  const cardIds = Object.keys(terminalCards).map(Number);
  if (cardIds.length <= 1) return;
  
  let currentIndex = cardIds.indexOf(activeCardId);
  let prevIndex = currentIndex - 1;
  if (prevIndex < 0) prevIndex = cardIds.length - 1; // Wrap around
  
  const prevCardId = cardIds[prevIndex];
  setActiveCard(prevCardId);
  
  const card = terminalCards[prevCardId];
  if (card && card.element) {
    card.element.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
}

function applyCssFullscreen(card, enable) {
  const iframeWrap = card.element.querySelector('.iframe-wrap');
  const fsBtn = card.element.querySelector('.card-fullscreen-btn');
  if (fsBtn) {
    if (enable) {
      fsBtn.innerHTML = '🗗';
      fsBtn.title = 'Exit Fullscreen';
    } else {
      fsBtn.innerHTML = '⛶';
      fsBtn.title = 'Fullscreen';
    }
  }
  if (enable) {
    card.element.classList.add('fullscreen-card');
    if (iframeWrap) {
      // Save current layout styles before entering fullscreen
      card.savedWidth = iframeWrap.style.width;
      card.savedMaxWidth = iframeWrap.style.maxWidth;
      card.savedHeight = iframeWrap.style.height;
      
      iframeWrap.style.flex = '1';
      iframeWrap.style.height = 'calc(100vh - 32px)';
      iframeWrap.style.width = '100vw';
      iframeWrap.style.maxWidth = '100vw';
    }
    card.element.style.display = 'flex';
    card.element.style.flexDirection = 'column';
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'set_fullscreen', value: true }, '*');
      setTimeout(() => card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*'), 100);
    }
  } else {
    card.element.classList.remove('fullscreen-card');
    if (iframeWrap) {
      iframeWrap.style.flex = '';
      // Restore previous layout styles or default if none saved
      iframeWrap.style.width = card.savedWidth || '';
      iframeWrap.style.maxWidth = card.savedMaxWidth || '';
      iframeWrap.style.height = card.savedHeight || '';
    }
    card.element.style.display = '';
    card.element.style.flexDirection = '';
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'set_fullscreen', value: false }, '*');
      setTimeout(() => card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*'), 100);
    }
  }
  
  // Update zoom button in header
  const btnZoom = document.getElementById('unified-zoom-btn');
  if (btnZoom && card.id === activeCardId) {
    if (enable) {
      btnZoom.textContent = 'Minimize';
      btnZoom.style.background = 'rgba(239, 68, 68, 0.2)';
      btnZoom.style.borderColor = '#ef4444';
      btnZoom.style.color = '#fca5a5';
    } else {
      btnZoom.textContent = 'Zoom';
      btnZoom.style.background = '';
      btnZoom.style.borderColor = '';
      btnZoom.style.color = '';
    }
  }
}

function toggleCardFullscreen(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  
  const isCurrentlyFullscreen = (document.fullscreenElement === card.iframe || card.element.classList.contains('fullscreen-card'));
  
  if (!isCurrentlyFullscreen) {
    if (card.iframe.requestFullscreen) {
      card.iframe.requestFullscreen().catch(err => {
        console.warn(`Native fullscreen request failed: ${err.message}. Falling back to CSS fullscreen.`);
        applyCssFullscreen(card, true);
      });
    } else {
      applyCssFullscreen(card, true);
    }
  } else {
    if (document.fullscreenElement === card.iframe) {
      if (document.exitFullscreen) {
        document.exitFullscreen();
      }
    } else {
      applyCssFullscreen(card, false);
    }
  }
}

document.addEventListener('fullscreenchange', () => {
  Object.values(terminalCards).forEach(card => {
    const isNativeFullscreen = (document.fullscreenElement === card.iframe);
    const hasFullscreenClass = card.element.classList.contains('fullscreen-card');
    
    if (isNativeFullscreen && !hasFullscreenClass) {
      applyCssFullscreen(card, true);
      if (navigator.keyboard && typeof navigator.keyboard.lock === 'function') {
        navigator.keyboard.lock(['Escape']).catch(err => {
          console.warn("Keyboard lock failed:", err);
        });
      }
    } else if (!isNativeFullscreen && hasFullscreenClass) {
      applyCssFullscreen(card, false);
      if (navigator.keyboard && typeof navigator.keyboard.unlock === 'function') {
        navigator.keyboard.unlock();
      }
    }
  });
});

function popOutCard(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  const url = card.iframe.src;
  window.open(url, '_blank', 'width=800,height=600,menubar=no,toolbar=no,location=no,status=no');
}

async function pipCard(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  
  if (!('documentPictureInPicture' in window)) {
    alert("Document Picture-in-Picture API is not supported in this browser.");
    return;
  }
  
  try {
    const pipWin = await documentPictureInPicture.requestWindow({
      width: 400,
      height: 300
    });
    
    card.isPip = true;
    card.pipWin = pipWin;
    
    // Copy stylesheets
    [...document.styleSheets].forEach((styleSheet) => {
      try {
        const cssRules = [...styleSheet.cssRules].map((rule) => rule.cssText).join('');
        const style = document.createElement('style');
        style.textContent = cssRules;
        pipWin.document.head.appendChild(style);
      } catch (e) {}
    });
    
    pipWin.document.body.style.margin = '0';
    pipWin.document.body.style.padding = '0';
    pipWin.document.body.style.background = '#000';
    pipWin.document.body.style.display = 'flex';
    pipWin.document.body.style.flexDirection = 'column';
    pipWin.document.body.style.height = '100vh';
    
    const nextSiblingBeforePip = card.element.nextSibling;
    
    // Apply flex layout to card element to fill the PiP window viewport
    card.element.style.flex = '1';
    card.element.style.display = 'flex';
    card.element.style.flexDirection = 'column';
    card.element.style.height = '100%';
    
    // Create a wrapper so the card takes full height in PiP
    const wrapper = document.createElement('div');
    wrapper.style.flex = '1';
    wrapper.style.display = 'flex';
    wrapper.style.flexDirection = 'column';
    wrapper.appendChild(card.element);
    pipWin.document.body.appendChild(wrapper);
    
    // Force the iframe wrapper inside the card to expand to fill 100% height
    const iframeWrap = card.element.querySelector('.iframe-wrap');
    if (iframeWrap) {
      iframeWrap.style.flex = '1';
      iframeWrap.style.height = '100%';
    }
    
    // Post initial fit message
    if (card.iframe && card.iframe.contentWindow) {
      setTimeout(() => {
        card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*');
      }, 80);
    }
    
    // Forward PiP window resize events to the terminal fit handler
    pipWin.addEventListener('resize', () => {
      if (card.iframe && card.iframe.contentWindow) {
        card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*');
      }
    });
    
    // Handle PiP window close to return the card
    pipWin.addEventListener('pagehide', () => {
      card.isPip = false;
      card.element.style.flex = '';
      card.element.style.display = '';
      card.element.style.flexDirection = '';
      card.element.style.height = '';
      
      const stackContainer = document.getElementById('terminal-stack-container');
      if (stackContainer) {
        if (nextSiblingBeforePip && stackContainer.contains(nextSiblingBeforePip)) {
          stackContainer.insertBefore(card.element, nextSiblingBeforePip);
        } else {
          stackContainer.appendChild(card.element);
        }
        if (iframeWrap) {
          iframeWrap.style.flex = '';
          iframeWrap.style.height = '320px';
        }
      }
      if (card.iframe && card.iframe.contentWindow) {
        setTimeout(() => {
          card.iframe.contentWindow.postMessage({ type: 'fit_viewport' }, '*');
        }, 100);
      }
    });
  } catch(e) {
    console.error("PiP failed", e);
    alert("Failed to enter PiP: " + e.message);
  }
}

window.addEventListener('resize', () => {
  adjustLayoutForViewport();
  if (typeof window.resetTerminalContainers === 'function') {
    window.resetTerminalContainers();
  }
  if (panelWorkspace.classList.contains('active')) {
    clearTimeout(resizeTimeout);
    resizeTimeout = setTimeout(() => {
      if (guac && guac.isConnected()) {
        const container = document.getElementById('gui-display-container');
        guac.sendSize(container.clientWidth || 360, container.clientHeight || 280);
      }
    }, 200);
  }
});

window.addEventListener('orientationchange', () => {
  setTimeout(adjustLayoutForViewport, 100);
});

// Visual Viewport API for Keyboard Auto-Fit on Outer Page (adjusts iframe height)
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', () => {
    window.scrollTo(0, 0); // Prevent keyboard-induced page scroll shifts
    adjustLayoutForViewport();
  });
}

// Initial layout adjustment
setTimeout(adjustLayoutForViewport, 50);

// Mobile Header Toolbar Collapse/Expand Toggle
(function initHeaderToggle() {
  const btnToggleHeader = document.getElementById('btn-toggle-header-collapse');
  const headerControls = document.getElementById('header-workspace-controls');
  if (!btnToggleHeader || !headerControls) return;

  const applyHeaderState = (collapsed) => {
    if (collapsed) {
      headerControls.style.display = 'none';
      btnToggleHeader.textContent = '▼ Toolbar';
      document.body.classList.add('header-collapsed');
    } else {
      headerControls.style.display = 'flex';
      btnToggleHeader.textContent = '▲ Toolbar';
      document.body.classList.remove('header-collapsed');
    }
    if (typeof fitAllTerminals === 'function') {
      setTimeout(fitAllTerminals, 80);
    }
  };

  const savedState = localStorage.getItem('mobile-header-collapsed') === 'true';
  applyHeaderState(savedState);

  btnToggleHeader.onclick = (e) => {
    e.stopPropagation();
    const isNowCollapsed = !document.body.classList.contains('header-collapsed');
    localStorage.setItem('mobile-header-collapsed', isNowCollapsed ? 'true' : 'false');
    applyHeaderState(isNowCollapsed);
  };
})();

// Mobile Quick Action Sheet Logic
function openMobileQuickSheet(cardId) {
  const sheet = document.getElementById('mobile-quick-action-sheet');
  const backdrop = document.getElementById('mobile-quick-action-backdrop');
  if (!sheet || !backdrop) return;
  
  initQuickSheetEvents();
  window._activeSheetCardId = cardId;
  backdrop.style.display = 'block';
  sheet.style.display = 'block';
  sheet.style.transition = 'transform 0.3s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.25s ease';
  
  requestAnimationFrame(() => {
    backdrop.style.opacity = '1';
    sheet.style.transform = 'translateY(0)';
  });
}

function closeMobileQuickSheet() {
  const sheet = document.getElementById('mobile-quick-action-sheet');
  const backdrop = document.getElementById('mobile-quick-action-backdrop');
  if (!sheet || !backdrop) return;
  
  sheet.style.transition = 'transform 0.3s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.25s ease';
  backdrop.style.opacity = '0';
  sheet.style.transform = 'translateY(100%)';
  
  setTimeout(() => {
    sheet.style.display = 'none';
    backdrop.style.display = 'none';
  }, 300);
}

function initQuickSheetEvents() {
  const sheet = document.getElementById('mobile-quick-action-sheet');
  const backdrop = document.getElementById('mobile-quick-action-backdrop');
  const closeBtn = document.getElementById('btn-close-quick-sheet');
  const dragHandle = document.getElementById('quick-sheet-drag-handle');
  const themeSel = document.getElementById('sheet-theme-select');
  const btnAddView = document.getElementById('sheet-btn-add-view');
  const btnToggleKb = document.getElementById('sheet-btn-toggle-kb');
  
  if (backdrop && !backdrop._hasQuickSheetBound) {
    backdrop._hasQuickSheetBound = true;
    backdrop.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      closeMobileQuickSheet();
    };
  }
  if (closeBtn && !closeBtn._hasQuickSheetBound) {
    closeBtn._hasQuickSheetBound = true;
    closeBtn.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      closeMobileQuickSheet();
    };
  }
  
  // Touch Drag-to-Dismiss Gesture on Drag Handle
  if (dragHandle && !dragHandle._hasQuickSheetBound) {
    dragHandle._hasQuickSheetBound = true;
    dragHandle.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      closeMobileQuickSheet();
    };
    
    let startY = 0;
    let currentY = 0;
    let isDragging = false;
    
    dragHandle.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length === 1) {
        startY = e.touches[0].clientY;
        currentY = startY;
        isDragging = true;
        sheet.style.transition = 'none';
      }
    }, { passive: true });
    
    dragHandle.addEventListener('touchmove', (e) => {
      if (!isDragging || !e.touches || e.touches.length === 0) return;
      currentY = e.touches[0].clientY;
      const deltaY = currentY - startY;
      if (deltaY > 0) {
        sheet.style.transform = `translateY(${deltaY}px)`;
        if (backdrop) backdrop.style.opacity = `${Math.max(0, 1 - deltaY / 250)}`;
      }
    }, { passive: true });
    
    dragHandle.addEventListener('touchend', (e) => {
      if (!isDragging) return;
      isDragging = false;
      sheet.style.transition = 'transform 0.3s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.25s ease';
      const deltaY = currentY - startY;
      if (deltaY > 60) {
        closeMobileQuickSheet();
      } else {
        sheet.style.transform = 'translateY(0)';
        if (backdrop) backdrop.style.opacity = '1';
      }
    });
  }
  if (themeSel && !themeSel._hasQuickSheetBound) {
    themeSel._hasQuickSheetBound = true;
    themeSel.onchange = () => {
      const newTheme = themeSel.value;
      const targetCardId = window._activeSheetCardId || activeCardId;
      if (targetCardId !== null && terminalCards[targetCardId]) {
        const card = terminalCards[targetCardId];
        if (card.theme) card.element.classList.remove(`theme-${card.theme}`);
        card.theme = newTheme;
        card.element.classList.add(`theme-${newTheme}`);
        if (card.iframe && card.iframe.contentWindow) {
          card.iframe.contentWindow.postMessage({ type: 'apply_theme', theme: newTheme }, '*');
        }
      }
      closeMobileQuickSheet();
    };
  }

  document.querySelectorAll('.sheet-layout-btn').forEach(btn => {
    if (!btn._hasQuickSheetBound) {
      btn._hasQuickSheetBound = true;
      btn.onclick = () => {
        const cols = parseInt(btn.dataset.cols, 10);
        const container = document.getElementById('terminal-stack-container');
        if (container) {
          container.classList.remove('columns-1', 'columns-2', 'columns-3');
          container.classList.add(`columns-${cols}`);
          if (typeof fitAllTerminals === 'function') fitAllTerminals();
        }
        closeMobileQuickSheet();
      };
    }
  });

  if (btnAddView && !btnAddView._hasQuickSheetBound) {
    btnAddView._hasQuickSheetBound = true;
    btnAddView.onclick = () => {
      openAddView();
      closeMobileQuickSheet();
    };
  }

  if (btnToggleKb && !btnToggleKb._hasQuickSheetBound) {
    btnToggleKb._hasQuickSheetBound = true;
    btnToggleKb.onclick = () => {
      if (activeCardId && terminalCards[activeCardId]) {
        const card = terminalCards[activeCardId];
        if (card.iframe && card.iframe.contentWindow) {
          card.iframe.contentWindow.postMessage({ type: 'toggle_keyboard' }, '*');
        }
      }
      closeMobileQuickSheet();
    };
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initQuickSheetEvents);
} else {
  initQuickSheetEvents();
}

// Mobile Touch D-Pad & Keybar Controller
function initMobileDpad() {
  const btnToggle = document.getElementById('btn-mobile-dpad-toggle');
  const keybar = document.getElementById('mobile-dpad-keybar');
  if (!btnToggle || !keybar) return;

  const isMobile = window.innerWidth <= 768 || window.location.pathname.includes('/mobile');
  if (isMobile) {
    btnToggle.style.display = 'flex';
  }

  btnToggle.onclick = (e) => {
    e.stopPropagation();
    const isOpen = window.getComputedStyle(keybar).display === 'flex';
    keybar.style.setProperty('display', isOpen ? 'none' : 'flex', 'important');
    btnToggle.style.background = isOpen ? 'rgba(17, 17, 27, 0.85)' : 'rgba(59, 130, 246, 0.85)';
    if (navigator.vibrate) navigator.vibrate(15);
  };

  document.querySelectorAll('.dpad-key-btn').forEach(btn => {
    const handleKeyPress = (e) => {
      e.preventDefault();
      e.stopPropagation();
      const key = btn.dataset.key;
      if (navigator.vibrate) navigator.vibrate(15);
      
      const targetCardId = activeCardId;
      if (targetCardId !== null && terminalCards[targetCardId]) {
        const card = terminalCards[targetCardId];
        if (card.iframe && card.iframe.contentWindow) {
          card.iframe.contentWindow.postMessage({ type: 'send_key', key: key }, '*');
        }
      }
    };
    
    btn.addEventListener('touchstart', handleKeyPress, { passive: false });
    btn.onclick = handleKeyPress;
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initMobileDpad);
} else {
  initMobileDpad();
}

// VNC modifiers
document.querySelectorAll('.gui-mod-btn').forEach(btn => {
  let isPressed = false;
  btn.onclick = () => {
    const keysym = parseInt(btn.getAttribute('data-key'));
    isPressed = !isPressed;
    btn.classList.toggle('active-state', isPressed);
    if (guac) guac.sendKeyEvent(keysym, isPressed);
  };
});

const kbTrigger = document.getElementById('btn-gui-keyboard-trigger');
const kbHelper = document.getElementById('gui-keyboard-helper');
if (kbTrigger) kbTrigger.onclick = (e) => {
  e.preventDefault();
  if (document.activeElement === kbHelper) {
    kbHelper.blur();
  } else {
    kbHelper.focus();
    kbHelper.select();
  }
};
kbHelper.oninput = (e) => {
  const text = e.target.value;
  if (guac) {
    for (let i = 0; i < text.length; i++) {
      const charCode = text.charCodeAt(i);
      guac.sendKeyEvent(charCode, true);
      guac.sendKeyEvent(charCode, false);
    }
  }
  kbHelper.value = '';
};
kbHelper.onkeydown = (e) => {
  if (!guac) return;
  if (e.key === 'Backspace') {
    guac.sendKeyEvent(65288, true);
    guac.sendKeyEvent(65288, false);
  } else if (e.key === 'Enter') {
    guac.sendKeyEvent(65293, true);
    guac.sendKeyEvent(65293, false);
  }
};

// ── Background Keep-Alive (Picture-in-Picture) ──────────────────────────────────

async function pipActiveView() {
  if (!('documentPictureInPicture' in window)) {
    alert("Document Picture-in-Picture API is not supported in this browser.");
    return;
  }

  let activeNode = null;
  const isTerminalActive = tabContentTerminal && tabContentTerminal.style.display !== 'none';
  const isGuiActive = tabContentGui && tabContentGui.style.display !== 'none';

  if (isGuiActive) {
    activeNode = document.getElementById('tab-content-gui');
  } else if (isTerminalActive) {
    activeNode = document.getElementById('terminal-stack-container');
  } else {
    activeNode = document.getElementById('panel-audio');
  }

  if (!activeNode) return;

  const placeholder = document.createElement('div');
  placeholder.id = 'pip-placeholder';
  activeNode.parentNode.insertBefore(placeholder, activeNode);

  try {
    const pipWin = await documentPictureInPicture.requestWindow({
      width: 800,
      height: 600
    });
    
    // Copy stylesheets
    [...document.styleSheets].forEach((styleSheet) => {
      try {
        const cssRules = [...styleSheet.cssRules].map((rule) => rule.cssText).join('');
        const style = document.createElement('style');
        style.textContent = cssRules;
        pipWin.document.head.appendChild(style);
      } catch (e) {}
    });
    
    pipWin.document.body.style.margin = '0';
    pipWin.document.body.style.padding = '0';
    pipWin.document.body.style.background = 'var(--bg)';
    pipWin.document.body.style.display = 'flex';
    pipWin.document.body.style.flexDirection = 'column';
    pipWin.document.body.style.height = '100vh';
    
    const wrapper = document.createElement('div');
    wrapper.style.flex = '1';
    wrapper.style.display = 'flex';
    wrapper.style.flexDirection = 'column';
    wrapper.style.overflow = 'auto';
    wrapper.appendChild(activeNode);
    pipWin.document.body.appendChild(wrapper);

    pipWin.addEventListener('pagehide', () => {
      placeholder.parentNode.insertBefore(activeNode, placeholder);
      placeholder.remove();
      
      const btnWsPip = document.getElementById('btn-workspace-pip');
      if (btnWsPip) {
        btnWsPip.style.background = 'rgba(139, 92, 246, 0.2)';
        btnWsPip.style.color = '#c4b5fd';
        btnWsPip.textContent = '📺 PiP';
      }
      
      const btnBanner = document.getElementById('btn-pip-banner');
      if (btnBanner) {
        btnBanner.textContent = 'Enable Lock';
        btnBanner.classList.add('active-state');
        btnBanner.style.background = '';
        btnBanner.style.color = '';
      }
    });

    const btnWsPip = document.getElementById('btn-workspace-pip');
    if (btnWsPip) {
      btnWsPip.style.background = 'var(--green)';
      btnWsPip.style.color = '#0d0d14';
      btnWsPip.textContent = 'Lock Active';
    }
    
    const btnBanner = document.getElementById('btn-pip-banner');
    if (btnBanner) {
      btnBanner.textContent = 'Lock Active';
      btnBanner.classList.remove('active-state');
      btnBanner.style.background = 'var(--green)';
      btnBanner.style.color = '#0d0d14';
    }
  } catch(e) {
    console.error("PiP failed", e);
    alert("Failed to enter PiP: " + e.message);
    placeholder.parentNode.insertBefore(activeNode, placeholder);
    placeholder.remove();
  }
}

document.getElementById('btn-pip-banner').onclick = pipActiveView;

const btnWorkspacePip = document.getElementById('btn-workspace-pip');
if (btnWorkspacePip) {
  btnWorkspacePip.onclick = pipActiveView;
}

function saveViewportStack() {
  const stack = [];
  for (const id in terminalCards) {
    const card = terminalCards[id];
    stack.push({
      node: card.node,
      socket: card.socket,
      session: card.session,
      theme: card.theme
    });
  }
  const stackContainer = document.getElementById('terminal-stack-container');
  let cols = 1;
  if (stackContainer) {
    if (stackContainer.classList.contains('columns-3')) cols = 3;
    else if (stackContainer.classList.contains('columns-2')) cols = 2;
  }
  const payload = {
    stack: stack,
    cols: cols,
    activeTheme: localStorage.getItem('active-theme') || 'catppuccin_mocha'
  };
  localStorage.setItem('viewport-stack', JSON.stringify(stack));
  localStorage.setItem('workspace-profile-active', JSON.stringify(payload));
  
  // Background sync to backend profile API (non-blocking)
  try {
    fetch('/api/tmux/save-profile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ profile: 'auto_saved_workspace', state: payload })
    }).catch(() => {});
  } catch(e) {}
}

function openThemeScope() {
  if (!activeCardId || !terminalCards[activeCardId]) return;
  const card = terminalCards[activeCardId];
  const node = card.node || 'local';
  const socket = card.socket || 'lte';
  const session = card.session || 'Dynamic';
  const theme = card.theme || 'catppuccin_mocha';
  
  // Format visual label for display
  const niceThemeName = document.querySelector(`#global-theme-select option[value="${theme}"]`)?.textContent || theme;
  
  document.getElementById('theme-scope-name').textContent = niceThemeName;
  document.getElementById('theme-scope-session-val').textContent = session;
  document.getElementById('theme-scope-node-val').textContent = node;
  document.getElementById('theme-scope-conn-val').textContent = `${node}:${socket}:${session}`;
  document.getElementById('theme-scope-card-val').textContent = `Viewport ${card.id + 1}`;
  
  // Try to pre-select existing rule mapping scope
  const connKey = `conn:${card.node || ''}:${card.socket || ''}:${card.session || ''}`;
  const sessKey = `session:${card.session || ''}`;
  const nodeKey = `node:${card.node || ''}`;
  
  let currentScope = 'card';
  try {
    const mapping = JSON.parse(localStorage.getItem('viewport-themes') || '{}');
    if (mapping[connKey] === theme) currentScope = 'conn';
    else if (card.session && mapping[sessKey] === theme) currentScope = 'session';
    else if (card.node && mapping[nodeKey] === theme) currentScope = 'node';
  } catch(e) {}
  
  const radio = document.querySelector(`input[name="theme-scope-option"][value="${currentScope}"]`);
  if (radio) radio.checked = true;
  
  document.getElementById('modal-theme-scope').style.display = 'flex';
}

function closeThemeScope() {
  document.getElementById('modal-theme-scope').style.display = 'none';
}

function saveThemeScope() {
  if (!activeCardId || !terminalCards[activeCardId]) return;
  const card = terminalCards[activeCardId];
  const option = document.querySelector('input[name="theme-scope-option"]:checked').value;
  const theme = card.theme || 'catppuccin_mocha';
  
  const connKey = `conn:${card.node || ''}:${card.socket || ''}:${card.session || ''}`;
  const sessKey = `session:${card.session || ''}`;
  const nodeKey = `node:${card.node || ''}`;
  const cardKey = `card-${card.id}`;
  
  try {
    const mapping = JSON.parse(localStorage.getItem('viewport-themes') || '{}');
    
    // Clean up old references to prevent overrides/conflicts
    delete mapping[connKey];
    if (card.session) delete mapping[sessKey];
    if (card.node) delete mapping[nodeKey];
    delete mapping[cardKey];
    
    // Save new mapping based on selected scope
    if (option === 'conn') {
      mapping[connKey] = theme;
    } else if (option === 'session' && card.session) {
      mapping[sessKey] = theme;
    } else if (option === 'node' && card.node) {
      mapping[nodeKey] = theme;
    } else {
      mapping[cardKey] = theme;
    }
    
    localStorage.setItem('viewport-themes', JSON.stringify(mapping));
  } catch(e) {
    console.error(e);
  }
  
  // Re-apply viewport themes to all matching viewports instantly!
  for (const id in terminalCards) {
    const c = terminalCards[id];
    // Check if the card has theme or matches the updated scope
    const matchesNode = (option === 'node' && c.node === card.node);
    const matchesSess = (option === 'session' && c.session === card.session);
    const matchesConn = (option === 'conn' && c.node === card.node && c.socket === card.socket && c.session === card.session);
    
    if (matchesNode || matchesSess || matchesConn || Number(id) === card.id) {
      // Force clear instances theme cache to trigger resolution
      c.theme = null;
      updateCardIframeThemeOnly(Number(id));
    }
  }
  
  saveViewportStack();
  closeThemeScope();
}

function updateCardIframeThemeOnly(cardId) {
  const card = terminalCards[cardId];
  if (!card) return;
  const node = card.node || '';
  const socket = card.socket || '';
  const session = card.session || '';
  
  // Resolve theme
  const key = `${node}:${socket}:${session}`;
  let theme = null;
  try {
    const mapping = JSON.parse(localStorage.getItem('viewport-themes') || '{}');
    if (mapping[`conn:${node}:${socket}:${session}`]) {
      theme = mapping[`conn:${node}:${socket}:${session}`];
    } else if (session && mapping[`session:${session}`]) {
      theme = mapping[`session:${session}`];
    } else if (node && mapping[`node:${node}`]) {
      theme = mapping[`node:${node}`];
    } else if (mapping[`card-${cardId}`]) {
      theme = mapping[`card-${cardId}`];
    }
  } catch (e) {}
  
  if (!theme) {
    if (cardId === 0) {
      theme = localStorage.getItem('active-theme') || 'catppuccin_mocha';
    } else {
      const themes = ['catppuccin_mocha', 'tokyonight', 'gruvbox_dark', 'nord', 'one_dark', 'dracula', 'solarized_dark', 'catppuccin_latte', 'kanagawa', 'rose_pine', 'everforest_dark', 'aura', 'monokai_pro', 'poimandres', 'nightfly'];
      theme = themes[cardId % themes.length];
    }
  }
  
  if (card.theme && card.theme !== theme) {
    card.element.classList.remove(`theme-${card.theme}`);
  }
  card.theme = theme;
  card.element.classList.add(`theme-${theme}`);
  
  if (activeCardId === cardId) {
    const themeSel = document.getElementById('global-theme-select');
    if (themeSel) {
      themeSel.value = theme;
    }
    applyDashboardTheme(theme);
  }
  
  // Send message to update theme inside iframe dynamically without reload
  if (card.iframe && card.iframe.contentWindow) {
    card.iframe.contentWindow.postMessage({ type: 'apply_theme', theme: theme }, '*');
  }
}

// ── Tmux Navigation & Macros Modals ──────────────────────────────────────────
function openTmuxNav() {
  document.getElementById('modal-tmux-nav').style.display = 'flex';
  loadTmuxNavTree();
}

function closeTmuxNav() {
  document.getElementById('modal-tmux-nav').style.display = 'none';
}

function openTmuxMacros() {
  document.getElementById('modal-tmux-macros').style.display = 'flex';
}

function closeTmuxMacros() {
  document.getElementById('modal-tmux-macros').style.display = 'none';
}

async function loadTmuxNavTree() {
  const container = document.getElementById('tmux-nav-tree');
  container.innerHTML = '<div style="text-align: center; color: var(--muted); padding: 2rem;">Loading tree...</div>';
  try {
    if (!activeCardId || !terminalCards[activeCardId]) {
      container.innerHTML = '<div style="text-align: center; color: var(--muted); padding: 2rem;">No active terminal selected.</div>';
      return;
    }
    const card = terminalCards[activeCardId];
    const node = card.node;
    const socket = card.socket;
    const resp = await fetch(`/api/tmux/tree?socket=${encodeURIComponent(socket)}&node=${encodeURIComponent(node)}`);
    const data = await resp.json();
    if (!data.tree || Object.keys(data.tree).length === 0) {
      container.innerHTML = '<div style="text-align: center; color: var(--muted); padding: 2rem;">No active tmux sessions found.</div>';
      return;
    }

    let html = '';
    for (const sess in data.tree) {
      html += `<div class="nav-sess-block">`;
      html += `  <div class="nav-sess-header" onclick="selectTmuxSession('${sess}')">`;
      html += `    <span>🗃️ Session: ${sess}</span>`;
      html += `    <span style="font-size: 0.65rem; background: rgba(255,255,255,0.1); padding: 0.1rem 0.35rem; border-radius: 4px;">Select</span>`;
      html += `  </div>`;
      html += `  <div class="nav-win-list">`;
      data.tree[sess].forEach(win => {
        const isWinActive = win.active ? ' active' : '';
        const isZoomed = win.zoomed || win.layout === 'max';
        const maxBtnLabel = isZoomed ? '🔍 Unmax' : '🔍 Max';
        const maxBtnStyle = isZoomed ? 'background: rgba(239, 68, 68, 0.2) !important; border-color: rgba(239, 68, 68, 0.4) !important; color: #fca5a5 !important;' : '';
        
        html += `    <div class="nav-win-container">`;
        html += `      <div style="display: flex; align-items: center; justify-content: space-between; gap: 0.35rem; width: 100%;">`;
        html += `        <div class="nav-win-item${isWinActive}" onclick="selectTmuxWindow('${sess}', '${win.index}')" style="flex: 1; margin-right: 0;">`;
        html += `          <span class="nav-win-name">🪟 ${win.name}</span>`;
        html += `          <span class="nav-win-index">${win.index}</span>`;
        html += `        </div>`;
        html += `        <button class="obsidian-btn macro-btn" onclick="toggleWindowMax('${sess}', '${win.index}', event)" style="height: 32px !important; min-height: 32px !important; font-size: 0.65rem !important; padding: 0 0.4rem !important; margin: 0 !important; width: auto !important; border-radius: 6px !important; flex-shrink: 0; ${maxBtnStyle}">${maxBtnLabel}</button>`;
        html += `      </div>`;
        
        if (win.panes && win.panes.length > 0) {
          html += `      <div class="nav-pane-list">`;
          win.panes.forEach(pane => {
            const isPaneActive = pane.active ? ' active' : '';
            html += `        <div class="nav-pane-item${isPaneActive}" onclick="selectTmuxPane('${sess}', '${win.index}', '${pane.index}')">`;
            html += `          <span class="nav-pane-title">⚡ Pane ${pane.index}: ${pane.title || 'shell'}</span>`;
            if (pane.active) {
              html += `          <span style="font-size: 0.6rem; color: #34d399; font-weight: bold; background: rgba(16, 185, 129, 0.15); padding: 0.05rem 0.25rem; border-radius: 3px;">ACTIVE</span>`;
            }
            html += `        </div>`;
          });
          html += `      </div>`;
        }
        html += `    </div>`;
      });
      html += `  </div>`;
      html += `</div>`;
    }
    container.innerHTML = html;
  } catch (err) {
    console.error(err);
    container.innerHTML = '<div style="text-align: center; color: var(--red); padding: 2rem;">Error loading tmux tree</div>';
  }
}

async function selectTmuxSession(session) {
  try {
    if (!activeCardId || !terminalCards[activeCardId]) return;
    const card = terminalCards[activeCardId];
    card.session = session;
    await syncUnifiedDropdownsForCard(card.id);
    await updateVoiceTarget(card.node, card.socket, session);
    updateCardIframe(card.id);
    closeTmuxNav();
  } catch (err) {
    console.error(err);
    alert("Error selecting session");
  }
}

async function selectTmuxWindow(session, index) {
  try {
    if (!activeCardId || !terminalCards[activeCardId]) return;
    const card = terminalCards[activeCardId];
    const node = card.node;
    const socket = card.socket;
    const resp = await fetch('/api/tmux/select-window', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session, window: index, socket, node })
    });
    const data = await resp.json();
    if (data.status === 'ok') {
      card.session = session;
      await syncUnifiedDropdownsForCard(card.id);
      await updateVoiceTarget(node, socket, session);
      updateCardIframe(card.id);
      closeTmuxNav();
    } else {
      alert("Failed to switch window");
    }
  } catch (err) {
    console.error(err);
    alert("Error selecting window");
  }
}

async function selectTmuxPane(session, windowIndex, paneIndex) {
  try {
    if (!activeCardId || !terminalCards[activeCardId]) return;
    const card = terminalCards[activeCardId];
    const node = card.node;
    const socket = card.socket;
    const resp = await fetch('/api/tmux/select-pane', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session, window: windowIndex, pane: paneIndex, socket, node })
    });
    const data = await resp.json();
    if (data.status === 'ok') {
      card.session = session;
      await syncUnifiedDropdownsForCard(card.id);
      await updateVoiceTarget(node, socket, session);
      updateCardIframe(card.id);
      closeTmuxNav();
    } else {
      alert("Failed to switch pane");
    }
  } catch (err) {
    console.error(err);
    alert("Error selecting pane");
  }
}

async function toggleWindowMax(session, index, event) {
  if (event) event.stopPropagation();
  try {
    if (!activeCardId || !terminalCards[activeCardId]) return;
    const card = terminalCards[activeCardId];
    const node = card.node;
    const socket = card.socket;
    
    const resp = await fetch('/api/tmux/toggle-max', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session, window: index, socket, node })
    });
    const data = await resp.json();
    if (data.status === 'ok') {
      await loadTmuxNavTree();
      updateCardIframe(card.id);
    } else {
      alert("Failed to toggle layout mode");
    }
  } catch (err) {
    console.error(err);
    alert("Error toggling layout mode");
  }
}

// ── Add View Explorer Modal Functions ───────────────────────────────────────
function openAddView() {
  document.getElementById('modal-add-view').style.display = 'flex';
  loadAddViewExplorer();
}

function closeAddView() {
  document.getElementById('modal-add-view').style.display = 'none';
}

async function loadAddViewExplorer() {
  const body = document.getElementById('add-view-explorer-body');
  body.innerHTML = '<div style="text-align: center; color: var(--muted); padding: 2rem;">Loading computers...</div>';
  try {
    const nodesResp = await fetch('/api/tmux/nodes');
    const nodesData = await nodesResp.json();
    if (!nodesData.nodes || nodesData.nodes.length === 0) {
      body.innerHTML = '<div style="text-align: center; color: var(--muted); padding: 2rem;">No computers found on Tailnet.</div>';
      return;
    }
    
    let html = '';
    nodesData.nodes.forEach(node => {
      html += `
        <div class="explorer-node-block" id="explorer-node-${node.node_id}">
          <div class="explorer-node-header" onclick="toggleExplorerNode('${node.node_id}')">
            <span style="display: inline-flex; align-items: center; gap: 0.5rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;"><span style="font-size: 1.05rem; line-height: 1; display: inline-block;">💻</span> <span style="font-size: 0.88rem; font-weight: 600; line-height: 1.2;">${node.name}</span></span>
            <div style="display: flex; align-items: center; gap: 0.5rem;">
              <button onclick="addExplorerCard('${node.node_id}', 'default', 'main', null, null); closeAddView(); event.stopPropagation();" class="explorer-attach-btn">🔌 Attach</button>
              <span class="chevron" id="chevron-node-${node.node_id}" style="font-size: 0.75rem; opacity: 0.7; flex-shrink: 0;">▼</span>
            </div>
          </div>
          <div class="explorer-node-content" id="content-node-${node.node_id}">
            <div style="color: var(--muted); text-align: center; padding: 0.5rem; font-size: 0.75rem;">Loading sockets...</div>
          </div>
        </div>
      `;
    });
    body.innerHTML = html;
  } catch (err) {
    console.error(err);
    body.innerHTML = '<div style="text-align: center; color: var(--red); padding: 2rem;">Error loading computers list</div>';
  }
}

async function toggleExplorerNode(nodeId) {
  const content = document.getElementById(`content-node-${nodeId}`);
  const chevron = document.getElementById(`chevron-node-${nodeId}`);
  if (!content || !chevron) return;

  if (content.style.display === 'block') {
    content.style.display = 'none';
    chevron.textContent = '▼';
  } else {
    content.style.display = 'block';
    chevron.textContent = '▲';
    
    // Load sockets if not already loaded
    if (content.dataset.loaded !== 'true') {
      try {
        const resp = await fetch(`/api/tmux/sockets?node=${encodeURIComponent(nodeId === 'local' ? '' : nodeId)}`);
        const data = await resp.json();
        if (!data.sockets || data.sockets.length === 0) {
          content.innerHTML = '<div style="color: var(--muted); text-align: center; padding: 0.6rem; font-size: 0.8rem;">No active tmux sockets found.</div>';
          return;
        }
        
        let html = '';
        data.sockets.forEach(sock => {
          const sockId = sock.replace(/[^a-zA-Z0-9]/g, '_');
          html += `
            <div class="explorer-socket-block">
              <div class="explorer-socket-header" onclick="toggleExplorerSocket('${nodeId}', '${sock}')">
                <span style="display: inline-flex; align-items: center; gap: 0.4rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;"><span style="font-size: 0.9rem; line-height: 1; display: inline-block;">🔌</span> <span style="font-size: 0.82rem; font-weight: 600; line-height: 1.2;">Socket: ${sock}</span></span>
                <span class="chevron" id="chevron-sock-${nodeId}-${sockId}" style="font-size: 0.7rem; opacity: 0.7; flex-shrink: 0;">▲</span>
              </div>
              <div class="explorer-socket-content" id="content-sock-${nodeId}-${sockId}" style="display: block;">
                <div style="color: var(--muted); text-align: center; padding: 0.4rem; font-size: 0.7rem;">Loading tmux tree...</div>
              </div>
            </div>
          `;
        });
        content.innerHTML = html;
        content.dataset.loaded = 'true';

        // Auto-expand and fetch tree for sockets automatically!
        for (const sock of data.sockets) {
          const sockId = sock.replace(/[^a-zA-Z0-9]/g, '_');
          const sockContent = document.getElementById(`content-sock-${nodeId}-${sockId}`);
          if (sockContent) {
            await fetchAndRenderExplorerSocket(nodeId, sock, sockContent);
          }
        }
      } catch (err) {
        console.error(err);
        content.innerHTML = '<div style="color: var(--red); text-align: center; padding: 0.6rem; font-size: 0.8rem;">Error loading sockets.</div>';
      }
    }
  }
}

async function toggleExplorerSocket(nodeId, socketName) {
  const sockId = socketName.replace(/[^a-zA-Z0-9]/g, '_');
  const content = document.getElementById(`content-sock-${nodeId}-${sockId}`);
  const chevron = document.getElementById(`chevron-sock-${nodeId}-${sockId}`);
  if (content.style.display === 'block') {
    content.style.display = 'none';
    chevron.textContent = '▼';
  } else {
    content.style.display = 'block';
    chevron.textContent = '▲';
    
    // Load tree if not already loaded
    if (content.dataset.loaded !== 'true') {
      await fetchAndRenderExplorerSocket(nodeId, socketName, content);
    }
  }
}

async function fetchAndRenderExplorerSocket(nodeId, socketName, content) {
  try {
    const actualNode = nodeId === 'local' ? '' : nodeId;
    const actualSocket = socketName === 'default' ? '' : socketName;
    const resp = await fetch(`/api/tmux/tree?socket=${encodeURIComponent(actualSocket)}&node=${encodeURIComponent(actualNode)}`);
    const data = await resp.json();
    if (!data.tree || Object.keys(data.tree).length === 0) {
      content.innerHTML = '<div style="color: var(--muted); text-align: center; padding: 0.4rem; font-size: 0.7rem;">No active sessions.</div>';
      return;
    }
    content.innerHTML = renderExplorerSocketTreeHtml(nodeId, socketName, data.tree);
    content.dataset.loaded = 'true';
  } catch (err) {
    console.error(err);
    content.innerHTML = '<div style="color: var(--red); text-align: center; padding: 0.4rem; font-size: 0.7rem;">Error loading sessions tree.</div>';
  }
}

function renderExplorerSocketTreeHtml(nodeId, socketName, tree) {
  let html = '';
  for (const sess in tree) {
    html += `
      <div class="nav-sess-block" style="margin-bottom: 0.75rem;">
        <div class="nav-sess-header" onclick="addExplorerCard('${nodeId}', '${socketName}', '${sess}', null, null)" style="font-size: 0.75rem; padding: 0.35rem 0.5rem;">
          <span>🗃️ Session: ${sess}</span>
          <span style="font-size: 0.6rem; background: rgba(255,255,255,0.1); padding: 0.05rem 0.25rem; border-radius: 3px;">+ View</span>
        </div>
        <div class="nav-win-list">
    `;
    
    tree[sess].forEach(win => {
      const isZoomed = win.zoomed || win.layout === 'max';
      const maxBtnLabel = isZoomed ? 'Unmax' : 'Max';
      const maxBtnStyle = isZoomed ? 'background: rgba(239, 68, 68, 0.2) !important; border-color: rgba(239, 68, 68, 0.4) !important; color: #fca5a5 !important;' : '';
      
      html += `
        <div class="nav-win-container" style="padding: 0.35rem;">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 0.35rem; width: 100%;">
            <div class="nav-win-item" onclick="addExplorerCard('${nodeId}', '${socketName}', '${sess}', '${win.index}', null)" style="flex: 1; padding: 0.4rem 0.6rem; margin-right: 0;">
              <span class="nav-win-name" style="font-size: 0.8rem;">🪟 ${win.name}</span>
              <span class="nav-win-index" style="font-size: 0.65rem;">+ Win ${win.index}</span>
            </div>
            <button class="obsidian-btn macro-btn" onclick="toggleExplorerWindowMax('${nodeId}', '${socketName}', '${sess}', '${win.index}', event)" style="height: 24px !important; min-height: 24px !important; font-size: 0.58rem !important; padding: 0 0.3rem !important; margin: 0 !important; width: auto !important; border-radius: 4px !important; flex-shrink: 0; ${maxBtnStyle}">${maxBtnLabel}</button>
          </div>
      `;
      
      if (win.panes && win.panes.length > 0) {
        html += `      <div class="nav-pane-list" style="margin-left: 0.5rem; padding-left: 0.5rem;">`;
        win.panes.forEach(pane => {
          html += `
            <div class="nav-pane-item" onclick="addExplorerCard('${nodeId}', '${socketName}', '${sess}', '${win.index}', '${pane.index}')" style="padding: 0.25rem 0.4rem;">
              <span class="nav-pane-title" style="font-size: 0.7rem;">⚡ Pane ${pane.index}: ${pane.title || 'shell'}</span>
              <span style="font-size: 0.55rem; color: #34d399; opacity: 0.7;">+ Pane</span>
            </div>
          `;
        });
        html += `      </div>`;
      }
      html += `  </div>`;
    });
    html += `
        </div>
      </div>
    `;
  }
  return html;
}

async function toggleExplorerWindowMax(nodeId, socketName, session, windowIdx, event) {
  if (event) event.stopPropagation();
  try {
    const actualNode = nodeId === 'local' ? '' : nodeId;
    const actualSocket = socketName === 'default' ? '' : socketName;
    
    const resp = await fetch('/api/tmux/toggle-max', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session, window: windowIdx, socket: actualSocket, node: actualNode })
    });
    const data = await resp.json();
    if (data.status === 'ok') {
      const sockId = socketName.replace(/[^a-zA-Z0-9]/g, '_');
      const content = document.getElementById(`content-sock-${nodeId}-${sockId}`);
      if (content) {
        content.innerHTML = '<div style="color: var(--muted); text-align: center; padding: 0.4rem; font-size: 0.7rem;">Updating layout...</div>';
        await fetchAndRenderExplorerSocket(nodeId, socketName, content);
      }
    } else {
      alert("Failed to toggle layout mode");
    }
  } catch (err) {
    console.error(err);
    alert("Error toggling layout mode");
  }
}

async function addExplorerCard(nodeId, socketName, session, windowIdx, paneIdx) {
  try {
    const actualNode = nodeId === 'local' ? '' : nodeId;
    const actualSocket = socketName === 'default' ? '' : socketName;
    
    // Add new terminal card
    await addTerminalCard(actualNode, actualSocket, session);
    
    // If a window is selected, or a pane is selected, trigger selection on backend
    if (windowIdx !== null && windowIdx !== undefined && windowIdx !== 'null') {
      if (paneIdx !== null && paneIdx !== undefined && paneIdx !== 'null') {
        // Pane selection
        await fetch('/api/tmux/select-pane', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session, window: windowIdx, pane: paneIdx, socket: actualSocket, node: actualNode })
        });
      } else {
        // Window selection
        await fetch('/api/tmux/select-window', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session, window: windowIdx, socket: actualSocket, node: actualNode })
        });
      }
    }
    
    // sync dropdowns for the active card
    if (activeCardId) {
      await syncUnifiedDropdownsForCard(activeCardId);
      updateCardIframe(activeCardId);
    }
    
    closeAddView();
  } catch (err) {
    console.error(err);
    alert("Error adding custom view");
  }
}

function sendTerminalKey(keyData) {
  if (activeCardId && terminalCards[activeCardId]) {
    const card = terminalCards[activeCardId];
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'send_key', key: keyData }, '*');
    }
  }
}

// Global action forwarding for macros modal buttons
function sendTerminalAction(actionName) {
  if (activeCardId && terminalCards[activeCardId]) {
    const card = terminalCards[activeCardId];
    if (card.iframe && card.iframe.contentWindow) {
      card.iframe.contentWindow.postMessage({ type: 'send_action', action: actionName }, '*');
    }
  }
}

// ── Audio Routing Profiles ──────────────────────────────────────────────────
async function refreshProfiles() {
  try {
    const r = await fetch('/api/profiles');
    const d = await r.json();
    const select = document.getElementById('profile-select');
    const label = document.getElementById('current-profile-label');
    const dot = document.getElementById('profile-dot');
    if (!select || !label || !dot) return;
    
    const curVal = select.value;
    
    const profiles = Object.values(d.profiles || {});
    select.innerHTML = profiles.map(p => 
      `<option value="${p.id}"${p.id === curVal ? ' selected' : ''}>${p.name}</option>`
    ).join('');
    if (profiles.length === 0) {
      select.innerHTML = '<option value="">No profiles configured</option>';
    }
    
    const activeId = d.active_profile_id;
    if (activeId && d.profiles && d.profiles[activeId]) {
      label.textContent = d.profiles[activeId].name;
      dot.style.background = 'var(--green)';
      if (!select.value) select.value = activeId;
    } else {
      label.textContent = 'none (manual)';
      dot.style.background = 'var(--yellow)';
    }
  } catch (e) {
    console.error('Failed to load profiles:', e);
  }
}

async function applyProfile() {
  const select = document.getElementById('profile-select');
  const profileId = select ? select.value : '';
  if (!profileId) return;
  
  try {
    const r = await fetch(`/api/profiles/${profileId}/apply`, { method: 'POST' });
    const res = await r.json();
    if (r.ok) {
      await refreshProfiles();
    } else {
      alert(`Failed to apply profile: ${res.error || 'unknown error'}`);
    }
  } catch (e) {
    alert(`Error: ${e.message}`);
  }
}

async function clearProfile() {
  try {
    const r = await fetch('/api/profiles/clear', { method: 'POST' });
    const res = await r.json();
    if (r.ok) {
      await refreshProfiles();
    } else {
      alert(`Failed to clear profile: ${res.error || 'unknown error'}`);
    }
  } catch (e) {
    alert(`Error: ${e.message}`);
  }
}

// ── Startup Initialization ─────────────────────────────────────────────────────
(function() {
  const h = window.location.hostname;
  const proto = window.location.protocol;
  const port = window.location.port || (proto === 'https:' ? '443' : '80');
  
  if (proto !== 'https:' && h !== 'localhost' && h !== '127.0.0.1') {
    const warn = document.getElementById('http-warning');
    const httpsUrl = 'https://' + h + ':' + port + '/mobile';
    warn.style.display = 'block';
    document.getElementById('https-url').innerHTML = `<a href="${httpsUrl}" style="color:#fff">${httpsUrl}</a>`;
  }
  
  const btnTmuxNav = document.getElementById('btn-tmux-nav');
  if (btnTmuxNav) btnTmuxNav.onclick = openTmuxNav;
  const btnTmuxMacros = document.getElementById('btn-tmux-macros');
  if (btnTmuxMacros) btnTmuxMacros.onclick = openTmuxMacros;

  if (typeof initScrollJoystick === 'function') {
    initScrollJoystick();
  }
  if (typeof initPaneScrollJoystick === 'function') {
    initPaneScrollJoystick();
  }
  if (typeof initUnifiedControls === 'function') {
    initUnifiedControls();
  }

  // Bind profiles events
  const btnApplyProf = document.getElementById('btn-apply-profile');
  if (btnApplyProf) btnApplyProf.onclick = applyProfile;
  const btnClearProf = document.getElementById('btn-clear-profile');
  if (btnClearProf) btnClearProf.onclick = clearProfile;

  refreshMics();
  refreshProfiles();
  refreshPeers();
  triggerAgentRefresh();
  setInterval(refreshPeers, 3000);
  setInterval(refreshProfiles, 5000);
  setInterval(triggerAgentRefresh, 5000);

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js')
      .then(reg => console.log('ServiceWorker registered', reg))
      .catch(err => console.error('ServiceWorker registration failed', err));
  }
})();

// ── Agent Chat Widget Helpers ───────────────────────────────────────────────
window.agentChatHistories = {};
window.selectedAgentId = null;
window.selectedAgentNodeId = 'local';

window.selectAgentForChat = function(agentId, agentName, nodeId) {
  window.selectedAgentId = agentId;
  window.selectedAgentNodeId = nodeId;
  
  // Highlight card in UI immediately
  document.querySelectorAll('.agent-sidebar-card').forEach(card => {
    if (card.getAttribute('data-agent-id') === agentId) {
      card.style.border = '1px solid #89b4fa';
      card.style.background = 'rgba(137, 180, 250, 0.05)';
    } else {
      card.style.border = '1px solid rgba(255,255,255,0.06)';
      card.style.background = 'rgba(255, 255, 255, 0.02)';
    }
  });

  // Display Chat Panel
  const chatDivider = document.getElementById('agent-chat-divider');
  const chatPanel = document.getElementById('agent-chat-panel');
  const chatName = document.getElementById('chat-agent-name');
  
  if (chatDivider) chatDivider.style.display = 'block';
  if (chatPanel) chatPanel.style.display = 'flex';
  if (chatName) chatName.textContent = `🤖 CHAT: ${agentName.toUpperCase()}`;
  
  // Setup History
  if (!window.agentChatHistories[agentId]) {
    window.agentChatHistories[agentId] = [];
    // Pre-populate with recent logs
    const ag = _lastAgents.find(a => a.id === agentId);
    if (ag && ag.recent_logs) {
      const sortedLogs = [...ag.recent_logs].reverse();
      sortedLogs.forEach(l => {
        const timeVal = l.created_at ? new Date(l.created_at).toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'}) : new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
        window.agentChatHistories[agentId].push({
          sender: 'agent',
          text: `[${l.action}] ${l.command || ''}`,
          time: timeVal
        });
      });
    }
  }
  
  window.renderChatHistory(agentId);
  
  // Attach keydown listener if not already done
  const inputEl = document.getElementById('agent-chat-input');
  if (inputEl && !inputEl.dataset.listenerAttached) {
    inputEl.dataset.listenerAttached = 'true';
    inputEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        window.sendAgentChatMessage();
      }
    });
  }
};

window.renderChatHistory = function(agentId) {
  const container = document.getElementById('agent-chat-history');
  if (!container) return;
  
  const history = window.agentChatHistories[agentId] || [];
  if (history.length === 0) {
    container.innerHTML = '<div style="color: rgba(255,255,255,0.4); font-size: 0.7rem; font-style: italic; text-align: center; margin-top: 1rem;">No messages yet.</div>';
    return;
  }
  
  container.innerHTML = history.map(msg => {
    let bubbleBg = 'rgba(255, 255, 255, 0.06)';
    let textColor = '#cdd6f4';
    let align = 'flex-start';
    let title = 'Agent';
    
    if (msg.sender === 'user') {
      bubbleBg = 'rgba(137, 180, 250, 0.15)';
      textColor = '#89b4fa';
      align = 'flex-end';
      title = 'You';
    } else if (msg.sender === 'system') {
      bubbleBg = 'rgba(239, 68, 68, 0.1)';
      textColor = '#fca5a5';
      align = 'center';
      title = 'System';
    }
    
    return `
      <div style="display: flex; flex-direction: column; align-items: ${align}; width: 100%; gap: 0.1rem;">
        <span style="font-size: 0.6rem; color: rgba(255,255,255,0.4); padding: 0 0.3rem;">${title} (${msg.time})</span>
        <div style="background: ${bubbleBg}; color: ${textColor}; padding: 0.4rem 0.6rem; border-radius: 8px; max-width: 85%; word-break: break-all; white-space: pre-wrap; line-height: 1.2; border: 1px solid rgba(255,255,255,0.03);">
          ${msg.text}
        </div>
      </div>
    `;
  }).join('');
  
  // Auto scroll
  container.scrollTop = container.scrollHeight;
};

window.sendAgentChatMessage = async function() {
  const agentId = window.selectedAgentId;
  const nodeId = window.selectedAgentNodeId || 'local';
  if (!agentId) return;
  
  const inputEl = document.getElementById('agent-chat-input');
  if (!inputEl) return;
  
  const message = inputEl.value.trim();
  if (!message) return;
  
  inputEl.value = '';
  
  const timeStr = new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
  window.agentChatHistories[agentId].push({
    sender: 'user',
    text: message,
    time: timeStr
  });
  window.renderChatHistory(agentId);
  
  try {
    const res = await fetch(`/api/agents/${agentId}/send-input?node=${encodeURIComponent(nodeId)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: message })
    });
    const data = await res.json();
    if (data.status !== 'success') {
      window.agentChatHistories[agentId].push({
        sender: 'system',
        text: `Error: ${data.error || 'Failed to send input'}`,
        time: timeStr
      });
      window.renderChatHistory(agentId);
    }
  } catch (e) {
    window.agentChatHistories[agentId].push({
      sender: 'system',
      text: `Network Error: ${e.message}`,
      time: timeStr
    });
    window.renderChatHistory(agentId);
  }
};

window.sendAgentControlKey = async function(key) {
  const agentId = window.selectedAgentId;
  const nodeId = window.selectedAgentNodeId || 'local';
  if (!agentId) return;
  
  const timeStr = new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
  window.agentChatHistories[agentId].push({
    sender: 'user',
    text: `Send Keys: ${key}`,
    time: timeStr
  });
  window.renderChatHistory(agentId);
  
  try {
    const res = await fetch(`/api/agents/${agentId}/send-input?node=${encodeURIComponent(nodeId)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: key })
    });
    const data = await res.json();
    if (data.status !== 'success') {
      window.agentChatHistories[agentId].push({
        sender: 'system',
        text: `Error: ${data.error || 'Failed to send input'}`,
        time: timeStr
      });
      window.renderChatHistory(agentId);
    }
  } catch (e) {
    window.agentChatHistories[agentId].push({
      sender: 'system',
      text: `Network Error: ${e.message}`,
      time: timeStr
    });
    window.renderChatHistory(agentId);
  }
};

window.closeAgentChat = function() {
  window.selectedAgentId = null;
  const chatDivider = document.getElementById('agent-chat-divider');
  const chatPanel = document.getElementById('agent-chat-panel');
  if (chatDivider) chatDivider.style.display = 'none';
  if (chatPanel) chatPanel.style.display = 'none';
  
  // Remove highlighted borders
  document.querySelectorAll('.agent-sidebar-card').forEach(card => {
    card.style.border = '1px solid rgba(255,255,255,0.06)';
    card.style.background = 'rgba(255, 255, 255, 0.02)';
  });
};

window.clearAgentChatHistory = function() {
  const agentId = window.selectedAgentId;
  if (!agentId) return;
  window.agentChatHistories[agentId] = [];
  window.renderChatHistory(agentId);
};

window.handleSelectedAgentDied = function() {
  const agentId = window.selectedAgentId;
  if (!agentId) return;
  
  // Disable input & send button
  const inputEl = document.getElementById('agent-chat-input');
  const sendBtn = document.getElementById('btn-send-agent-chat');
  if (inputEl) inputEl.disabled = true;
  if (sendBtn) sendBtn.disabled = true;
  
  // Append system message once
  const history = window.agentChatHistories[agentId] || [];
  const lastMsg = history[history.length - 1];
  if (!lastMsg || lastMsg.text !== 'System: Selected agent has terminated.') {
    const timeStr = new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
    history.push({
      sender: 'system',
      text: 'System: Selected agent has terminated.',
      time: timeStr
    });
    window.renderChatHistory(agentId);
  }
};

// ── Remote Streaming Gateway Client Controller ──────────────────────────────
window.RemoteGatewayClient = {
  async getSupportedProtocols() {
    try {
      const res = await fetch('/api/remote/protocols');
      return await res.json();
    } catch (e) {
      console.warn('Failed to fetch remote protocols:', e);
      return { protocols: [] };
    }
  },

  async getActiveSessions() {
    try {
      const res = await fetch('/api/remote/sessions');
      return await res.json();
    } catch (e) {
      console.warn('Failed to fetch remote sessions:', e);
      return { sessions: [] };
    }
  },

  async launchSession(config) {
    try {
      const res = await fetch('/api/remote/launch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(config)
      });
      return await res.json();
    } catch (e) {
      console.error('Failed to launch remote session:', e);
      return { error: e.message };
    }
  },

  async terminateSession(sessionId) {
    try {
      const res = await fetch(`/api/remote/session/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE'
      });
      return await res.json();
    } catch (e) {
      console.error(`Failed to terminate remote session ${sessionId}:`, e);
      return { error: e.message };
    }
  },

  async startWaypipe(node, command, compress = 'lz4') {
    try {
      const res = await fetch('/api/waypipe/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ node, command, compress })
      });
      return await res.json();
    } catch (e) {
      console.error('Failed to start Waypipe session:', e);
      return { status: 'error', message: e.message };
    }
  },

  async stopWaypipe(sessionId) {
    try {
      const res = await fetch('/api/waypipe/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId })
      });
      return await res.json();
    } catch (e) {
      console.error(`Failed to stop Waypipe session ${sessionId}:`, e);
      return { status: 'error', message: e.message };
    }
  },

  async getWaypipeSessions() {
    try {
      const res = await fetch('/api/waypipe/sessions');
      return await res.json();
    } catch (e) {
      console.warn('Failed to fetch Waypipe sessions:', e);
      return { sessions: [] };
    }
  }
};





// Text inject logic
window.openTextInjectModal = function() {
  const modal = document.getElementById('text-inject-modal');
  if (!modal) return;
  const input = document.getElementById('text-inject-input');
  input.value = '';
  modal.style.display = 'flex';
  setTimeout(() => input.focus(), 100);
};

window.submitTextInject = function(appendEnter) {
  const modal = document.getElementById('text-inject-modal');
  const input = document.getElementById('text-inject-input');
  if (!modal || !input) return;
  
  let text = input.value;
  if (!text) return;
  if (appendEnter) {
    text += '\r';
  }
  
  if (typeof activeCardId !== 'undefined' && activeCardId !== null && typeof terminalCards !== 'undefined' && terminalCards[activeCardId]) {
    const iframe = terminalCards[activeCardId].element.querySelector('iframe');
    if (iframe && iframe.contentWindow) {
      iframe.contentWindow.postMessage({ type: 'send_key', key: text }, '*');
    }
  }
  
  modal.style.display = 'none';
};

// Photo upload to terminal logic
async function uploadTerminalImageBase64(base64Data) {
  let session = "";
  let socket = "default";
  let pane = "";
  try {
    if (typeof activeCardId !== 'undefined' && activeCardId !== null && typeof terminalCards !== 'undefined' && terminalCards[activeCardId]) {
      const el = terminalCards[activeCardId].element;
      session = el.getAttribute('data-session') || "";
      socket = el.getAttribute('data-socket') || "default";
      pane = el.getAttribute('data-pane') || "";
    }
  } catch(e) {}

  try {
    const response = await fetch('/api/upload-clipboard-image', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ 
        image_base64: base64Data,
        session: session,
        socket: socket,
        pane: pane
      })
    });
    
    if (response.ok) {
      // Show toast
      const toast = document.createElement('div');
      toast.style.position = 'fixed';
      toast.style.bottom = '20px';
      toast.style.right = '20px';
      toast.style.background = 'rgba(16, 185, 129, 0.9)';
      toast.style.color = '#fff';
      toast.style.padding = '10px 20px';
      toast.style.borderRadius = '8px';
      toast.style.boxShadow = '0 4px 12px rgba(0,0,0,0.3)';
      toast.style.zIndex = '99999';
      toast.style.backdropFilter = 'blur(10px)';
      toast.innerHTML = '📷 Photo Sent to Terminal';
      document.body.appendChild(toast);
      
      setTimeout(() => {
        toast.style.opacity = '0';
        toast.style.transition = 'opacity 0.5s';
        setTimeout(() => toast.remove(), 500);
      }, 3000);
    } else {
      console.error("Upload failed", await response.text());
    }
  } catch (err) {
    console.error("Failed to upload photo:", err);
  }
}

function handleTerminalPhotoUpload(event) {
  const file = event.target.files[0];
  if (!file) return;
  
  const reader = new FileReader();
  reader.onload = function(e) {
    uploadTerminalImageBase64(e.target.result);
  };
  reader.readAsDataURL(file);
  
  // Reset input
  event.target.value = '';
}
