  let term = null, termWs = null, fitAddon = null, ctrlActive = false, sendResize = null, reconnectTimer = null, scale = 1, toggleKeyboard = null, reconnectDelay = 3000;
  let isFullscreen = (window.self === window.top); // Default to non-fullscreen inside parent frame, but true standalone
  let naturalCols = 120, naturalRows = 30;
  const urlParams = new URLSearchParams(window.location.search);
  const session = urlParams.get('session') || '';
  const node = urlParams.get('node') || '';
  const socket = urlParams.get('socket') || '';
  const isDesktop = urlParams.get('desktop') === '1';
  if (isDesktop || isFullscreen) {
    document.body.classList.add('desktop-layout');
  }

  let fitMode = 'fit'; // 'fit' or 'fill'

  let fitTimeout = null;
  function fitTerminalToViewport() {
    if (fitTimeout) clearTimeout(fitTimeout);
    fitTimeout = setTimeout(doFitTerminalToViewport, 50);
  }

  function doFitTerminalToViewport() {
    if (!term) return;
    const termEl = document.getElementById('terminal-container');
    const wrap = document.getElementById('terminal-container-box-wrap');
    if (!wrap) return;

    // Measure the actual terminal grid dimensions directly from the xterm DOM elements
    const screenEl = termEl.querySelector('.xterm-screen') || termEl.querySelector('.xterm-rows');
    let termWidth = screenEl ? screenEl.clientWidth : (term.cols * 7.2);
    let termHeight = screenEl ? screenEl.clientHeight : (term.rows * 15);
    
    // Fallback to defaults if not yet rendered
    if (termWidth <= 0) termWidth = term.cols * 7.2;
    if (termHeight <= 0) termHeight = term.rows * 15;

    // Dynamically measure the padding and borders of the terminal container box
    let paddingOffsetX = 0;
    let paddingOffsetY = 0;
    const termElStyle = window.getComputedStyle(termEl);
    if (termElStyle) {
      paddingOffsetX = parseFloat(termElStyle.paddingLeft) + parseFloat(termElStyle.paddingRight) +
                       parseFloat(termElStyle.borderLeftWidth) + parseFloat(termElStyle.borderRightWidth);
      paddingOffsetY = parseFloat(termElStyle.paddingTop) + parseFloat(termElStyle.paddingBottom) +
                       parseFloat(termElStyle.borderTopWidth) + parseFloat(termElStyle.borderBottomWidth);
    }
    
      wrap.style.display = 'flex';
    wrap.style.flexDirection = 'column';
    wrap.style.flex = '1';
    wrap.style.position = 'relative';
    wrap.style.overflow = 'hidden';

    termEl.style.width = '100%';
    termEl.style.height = '100%';
    termEl.style.position = 'relative';

    const scaler = document.getElementById('terminal-scaler');
    if (scaler) {
      scaler.style.width = '100%';
      scaler.style.height = '100%';
      scaler.style.transform = 'none';
      scaler.style.position = 'relative';
    }

    if (fitAddon) {
      try {
        fitAddon.fit();
        if (term.rows > 0 && term.cols > 0 && typeof sendResize === 'function') {
          sendResize();
        }
      } catch(e) {}
    }

    const containerWidth = wrap.clientWidth;
    const containerHeight = wrap.clientHeight;
    if (containerWidth <= 0 || containerHeight <= 0) return;

    const scaledWidth = (termWidth + paddingOffsetX) * scale;
    const scaledHeight = (termHeight + paddingOffsetY) * scale;

    // Add wrapper padding and visible toolbar offsets to prevent shrinking feedback loops
    const wrapperEl = document.querySelector('.terminal-wrapper');
    let wrapperPaddingX = 0;
    let wrapperPaddingY = 0;
    if (wrapperEl) {
      const style = window.getComputedStyle(wrapperEl);
      wrapperPaddingX = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
      wrapperPaddingY = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
    }

    const topToolbar = document.querySelector('.scrolling-toolbar');
    const bottomToolbar = document.getElementById('term-nav-bar');
    const dpad = document.getElementById('dpad-box');

    let extraHeight = wrapperPaddingY;
    if (topToolbar && window.getComputedStyle(topToolbar).display !== 'none') {
      extraHeight += topToolbar.offsetHeight || 38;
    }
    if (bottomToolbar && window.getComputedStyle(bottomToolbar).display !== 'none') {
      extraHeight += bottomToolbar.offsetHeight || 46;
    }
    if (dpad && window.getComputedStyle(dpad).display !== 'none') {
      extraHeight += dpad.offsetHeight || 50;
    }

    const totalHeight = scaledHeight + extraHeight;
    const totalWidth = scaledWidth + wrapperPaddingX;

    try {
      window.parent.postMessage({
        type: 'terminal_resize',
        height: Math.ceil(totalHeight),
        width: Math.ceil(totalWidth),
        termWidth: Math.ceil(termWidth + paddingOffsetX),
        termHeight: Math.ceil(termHeight + paddingOffsetY)
      }, '*');
    } catch (err) {}
  }

  const isMobileDevice = /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini/i.test(navigator.userAgent) || ((window.top ? window.top.innerWidth : window.innerWidth) <= 768 && urlParams.get('desktop') !== '1');

  function setFullscreenMode(enabled) {
    isFullscreen = enabled;
    
    if (isDesktop || (isFullscreen && !isMobileDevice)) {
      document.body.classList.add('desktop-layout');
    } else {
      document.body.classList.remove('desktop-layout');
    }
    
    if (isFullscreen) {
      document.body.classList.add('fullscreen-layout');
    } else {
      document.body.classList.remove('fullscreen-layout');
    }
    
    const isEmbedded = (window.self !== window.top);
    const headerBar = document.querySelector('.terminal-header-bar');
    const topToolbar = document.querySelector('.scrolling-toolbar');
    const bottomToolbar = document.getElementById('term-nav-bar');
    const dpad = document.getElementById('dpad-box');
    
    if (!isEmbedded && (isMobileDevice || isFullscreen)) {
      if (headerBar) headerBar.style.setProperty('display', 'flex', 'important');
      if (topToolbar) topToolbar.style.setProperty('display', 'flex', 'important');
      if (bottomToolbar) bottomToolbar.style.setProperty('display', 'flex', 'important');
      if (dpad) {
        dpad.style.setProperty('display', dpad.dataset.wasActive === 'true' ? 'grid' : 'none', 'important');
      }
    } else {
      // Embedded inside card iframe: hide all redundant inner toolbars
      if (headerBar) headerBar.style.setProperty('display', 'none', 'important');
      if (topToolbar) topToolbar.style.setProperty('display', 'none', 'important');
      if (bottomToolbar) bottomToolbar.style.setProperty('display', 'none', 'important');
      if (dpad) dpad.style.setProperty('display', 'none', 'important');
    }
    
    fitTerminalToViewport();
    if (isFullscreen) {
      // Trigger additional fits to handle native window transition delay
      setTimeout(fitTerminalToViewport, 150);
      setTimeout(fitTerminalToViewport, 400);
      setTimeout(fitTerminalToViewport, 800);
    }
  }

  function connectTerminalSocket(sess, initialCols, initialRows) {
    if (termWs) {
      try { termWs.close(); } catch(e) {}
      termWs = null;
    }
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = wsProto + '//' + window.location.host + '/ws/tmux?session=' + encodeURIComponent(sess) + '&node=' + encodeURIComponent(node) + '&socket=' + encodeURIComponent(socket) + '&cols=' + initialCols + '&rows=' + initialRows;
    termWs = new WebSocket(wsUrl);
    window.termWs = termWs;
    
    let reconnectAttempts = 0;
    const maxReconnectAttempts = 5;

    function hideReconnectingBadge() {
      const badge = document.getElementById('reconnecting-badge');
      if (badge) badge.remove();
    }

    function showReconnectingBadge(attempt, delayMs) {
      let badge = document.getElementById('reconnecting-badge');
      if (!badge) {
        badge = document.createElement('div');
        badge.id = 'reconnecting-badge';
        badge.style.cssText = 'position: absolute; top: 10px; right: 10px; z-index: 8000; background: rgba(245, 158, 11, 0.9); color: #000; font-size: 0.72rem; font-weight: 700; padding: 0.25rem 0.6rem; border-radius: 9999px; box-shadow: 0 4px 12px rgba(0,0,0,0.5); backdrop-filter: blur(8px); display: flex; align-items: center; gap: 0.4rem; pointer-events: none;';
        document.body.appendChild(badge);
      }
      badge.innerHTML = `<span>🔌 Reconnecting (attempt ${attempt}/${maxReconnectAttempts})...</span>`;
    }

    termWs.onopen = () => {
      reconnectAttempts = 0;
      hideReconnectingBadge();
      const exitOverlay = document.getElementById('terminal-exit-overlay');
      if (exitOverlay) exitOverlay.remove();

      term.write('\r\n*** Connected to tmux ***\r\n\r\n');
      sendResize();
      try {
        window.parent.postMessage({
          type: 'terminal_status',
          status: 'connected',
          session: session,
          node: node,
          socket: socket
        }, '*');
      } catch (e) {}
    };
    termWs.binaryType = 'arraybuffer';
    termWs.onmessage = (event) => {
      if (event.data instanceof ArrayBuffer) {
        term.write(new Uint8Array(event.data));
      } else {
        if (typeof event.data === 'string' && event.data.startsWith('{')) {
          try {
            const parsed = JSON.parse(event.data);
            if (parsed.event === 'theme_updated' && parsed.theme) {
              const normalized = parsed.theme.toLowerCase().replace(/\s+/g, '_');
              applyTheme(normalized);
              return;
            }
          } catch (e) {}
        }
        term.write(event.data);
      }
    };
    
    function showTerminatedOverlay() {
      let overlay = document.getElementById('terminal-exit-overlay');
      if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'terminal-exit-overlay';
        overlay.style.cssText = 'position: absolute; inset: 0; background: rgba(10, 10, 15, 0.88); backdrop-filter: blur(8px); display: flex; flex-direction: column; align-items: center; justify-content: center; z-index: 9999; color: #fff; text-align: center; gap: 1rem; padding: 1.5rem;';
        overlay.innerHTML = `
          <div style="font-size: 2.5rem;">🔌</div>
          <h3 style="margin: 0; font-size: 1.1rem; color: #f38ba8; font-weight: 700;">Terminal Session Exited</h3>
          <p style="margin: 0; font-size: 0.8rem; color: #a6adc8; max-width: 280px;">The terminal process was closed. Reconnect or remove this card view.</p>
          <div style="display: flex; gap: 0.6rem; margin-top: 0.5rem;">
            <button id="btn-exit-reconnect" style="background: rgba(16, 185, 129, 0.25); border: 1px solid #10b981; color: #34d399; padding: 0.5rem 1rem; border-radius: 8px; font-weight: 600; font-size: 0.8rem; cursor: pointer;">🔄 Reconnect</button>
            <button id="btn-exit-close-card" style="background: rgba(239, 68, 68, 0.25); border: 1px solid #ef4444; color: #fca5a5; padding: 0.5rem 1rem; border-radius: 8px; font-weight: 600; font-size: 0.8rem; cursor: pointer;">✕ Close Card</button>
          </div>
        `;
        document.body.appendChild(overlay);
        
        document.getElementById('btn-exit-reconnect').onclick = () => {
          overlay.remove();
          reconnectAttempts = 0;
          connectTerminalSocket(sess, initialCols, initialRows);
        };
        document.getElementById('btn-exit-close-card').onclick = () => {
          try {
            window.parent.postMessage({ type: 'close_card' }, '*');
          } catch(e) {}
        };
      }
    }

    termWs.onclose = () => {
      try {
        window.parent.postMessage({
          type: 'terminal_status',
          status: 'disconnected',
          session: session,
          node: node,
          socket: socket
        }, '*');
      } catch (e) {}

      if (reconnectAttempts < maxReconnectAttempts) {
        reconnectAttempts++;
        const backoffMs = Math.min(30000, 1000 * Math.pow(2, reconnectAttempts - 1));
        showReconnectingBadge(reconnectAttempts, backoffMs);
        
        reconnectTimer = setTimeout(() => {
          connectTerminalSocket(sess, initialCols, initialRows);
        }, backoffMs);
      } else {
        hideReconnectingBadge();
        showTerminatedOverlay();
      }
    };
    termWs.onerror = () => {
      // termWs.onclose handles reconnection
    };
    
    term.onData((data) => {
      // Filter out Device Attributes (DA1, DA2) responses emitted by xterm.js
      // which would otherwise leak into the remote tmux shell prompt due to network latency.
      if (data.match(/^\x1b\[[?>][0-9;]*c$/)) {
        return;
      }
      
      if (termWs && termWs.readyState === WebSocket.OPEN) {
        if (ctrlActive) {
          if (data.length === 1) {
            const code = data.charCodeAt(0);
            if (code >= 97 && code <= 122) data = String.fromCharCode(code - 96);
          }
          ctrlActive = false;
          document.querySelector('[data-key="ctrl"]').classList.remove('active-state');
        }
        termWs.send(data);
      }
      
      try {
        console.log("Local keypress posted to parent:", data);
        window.parent.postMessage({
          type: 'terminal_keypress',
          key: data
        }, '*');
      } catch (err) {}
    });

    sendResize = function() {
      if (!term || !termWs || termWs.readyState !== WebSocket.OPEN) return;
      if (fitAddon) {
        try {
          fitAddon.fit();
        } catch (e) {}
      }
      const wrap = document.getElementById('terminal-container-box-wrap');
      if (!wrap) return;
      const screenEl = document.querySelector('.xterm-screen') || document.querySelector('.xterm-rows');
      let charWidth = (screenEl && term.cols > 0 && screenEl.clientWidth > 0) ? (screenEl.clientWidth / term.cols) : 7.2;
      let charHeight = (screenEl && term.rows > 0 && screenEl.clientHeight > 0) ? (screenEl.clientHeight / term.rows) : 15;
      if (!charWidth || isNaN(charWidth) || charWidth <= 0) charWidth = 7.2;
      if (!charHeight || isNaN(charHeight) || charHeight <= 0) charHeight = 15;
      
      let computedCols = Math.floor(wrap.clientWidth / charWidth);
      let computedRows = Math.floor(wrap.clientHeight / charHeight);
      if (isNaN(computedCols) || computedCols < 20) computedCols = 20;
      if (isNaN(computedRows) || computedRows < 5) computedRows = 5;
      computedCols = Math.floor(computedCols);
      computedRows = Math.floor(computedRows);
      
      if (computedCols !== term.cols || computedRows !== term.rows) {
        try {
          term.resize(computedCols, computedRows);
        } catch (resizeErr) {}
      }
      termWs.send(JSON.stringify({
        type: 'resize',
        cols: term.cols,
        rows: term.rows
      }));
    };
  }

  const THEME_PRESETS = {
    catppuccin_mocha: {
      css: {
        '--bg': '#1e1e2e',
        '--surface': 'rgba(30, 30, 46, 0.75)',
        '--border': 'rgba(88, 91, 112, 0.15)',
        '--accent': '#89b4fa',
        '--accent2': '#f5c2e7',
        '--text': '#cdd6f4',
        '--muted': '#585b70'
      },
      xterm: {
        background: '#1e1e2e', foreground: '#cdd6f4', cursor: '#89b4fa', cursorAccent: '#1e1e2e',
        black: '#45475a', red: '#f38ba8', green: '#a6e3a1', yellow: '#f9e2af',
        blue: '#89b4fa', magenta: '#f5c2e7', cyan: '#94e2d5', white: '#bac2de',
        brightBlack: '#585b70', brightRed: '#f38ba8', brightGreen: '#a6e3a1', brightYellow: '#f9e2af',
        brightBlue: '#89b4fa', brightMagenta: '#f5c2e7', brightCyan: '#94e2d5', brightWhite: '#a6adc8'
      }
    },
    tokyonight: {
      css: {
        '--bg': '#1a1b26',
        '--surface': 'rgba(26, 27, 38, 0.8)',
        '--border': 'rgba(65, 72, 104, 0.15)',
        '--accent': '#7aa2f7',
        '--accent2': '#bb9af7',
        '--text': '#c0caf5',
        '--muted': '#565f89'
      },
      xterm: {
        background: '#1a1b26', foreground: '#c0caf5', cursor: '#7aa2f7', cursorAccent: '#1a1b26',
        black: '#15161e', red: '#f7768e', green: '#9ece6a', yellow: '#e0af68',
        blue: '#7aa2f7', magenta: '#bb9af7', cyan: '#7dcfff', white: '#a9b1d6',
        brightBlack: '#414868', brightRed: '#f7768e', brightGreen: '#9ece6a', brightYellow: '#e0af68',
        brightBlue: '#7aa2f7', brightMagenta: '#bb9af7', brightCyan: '#7dcfff', brightWhite: '#c0caf5'
      }
    },
    gruvbox_dark: {
      css: {
        '--bg': '#282828',
        '--surface': 'rgba(40, 40, 40, 0.85)',
        '--border': 'rgba(146, 131, 116, 0.2)',
        '--accent': '#fabd2f',
        '--accent2': '#fe8019',
        '--text': '#ebdbb2',
        '--muted': '#928374'
      },
      xterm: {
        background: '#282828', foreground: '#ebdbb2', cursor: '#fabd2f', cursorAccent: '#282828',
        black: '#282828', red: '#cc241d', green: '#98971a', yellow: '#d79921',
        blue: '#458588', magenta: '#b16286', cyan: '#689d6a', white: '#a89984',
        brightBlack: '#928374', brightRed: '#fb4934', brightGreen: '#b8bb26', brightYellow: '#fabd2f',
        brightBlue: '#83a598', brightMagenta: '#d3869b', brightCyan: '#8ec07c', brightWhite: '#ebdbb2'
      }
    },
    nord: {
      css: {
        '--bg': '#2e3440',
        '--surface': 'rgba(46, 52, 64, 0.85)',
        '--border': 'rgba(76, 86, 106, 0.2)',
        '--accent': '#88c0d0',
        '--accent2': '#81a1c1',
        '--text': '#eceff4',
        '--muted': '#4c566a'
      },
      xterm: {
        background: '#2e3440', foreground: '#d8dee9', cursor: '#88c0d0', cursorAccent: '#2e3440',
        black: '#3b4252', red: '#bf616a', green: '#a3be8c', yellow: '#ebcb8b',
        blue: '#81a1c1', magenta: '#b48ead', cyan: '#88c0d0', white: '#e5e9f0',
        brightBlack: '#4c566a', brightRed: '#bf616a', brightGreen: '#a3be8c', brightYellow: '#ebcb8b',
        brightBlue: '#81a1c1', brightMagenta: '#b48ead', brightCyan: '#8fbcbb', brightWhite: '#eceff4'
      }
    },
    one_dark: {
      css: {
        '--bg': '#282c34',
        '--surface': 'rgba(40, 44, 52, 0.8)',
        '--border': 'rgba(92, 99, 112, 0.2)',
        '--accent': '#61afef',
        '--accent2': '#c678dd',
        '--text': '#abb2bf',
        '--muted': '#5c6370'
      },
      xterm: {
        background: '#282c34', foreground: '#abb2bf', cursor: '#61afef', cursorAccent: '#282c34',
        black: '#1e2127', red: '#e06c75', green: '#98c379', yellow: '#d19a66',
        blue: '#61afef', magenta: '#c678dd', cyan: '#56b6c2', white: '#abb2bf',
        brightBlack: '#5c6370', brightRed: '#e06c75', brightGreen: '#98c379', brightYellow: '#d19a66',
        brightBlue: '#61afef', brightMagenta: '#c678dd', brightCyan: '#56b6c2', brightWhite: '#ffffff'
      }
    },
    dracula: {
      css: {
        '--bg': '#282a36',
        '--surface': 'rgba(40, 42, 54, 0.8)',
        '--border': 'rgba(68, 71, 90, 0.2)',
        '--accent': '#bd93f9',
        '--accent2': '#ff79c6',
        '--text': '#f8f8f2',
        '--muted': '#6272a4'
      },
      xterm: {
        background: '#282a36', foreground: '#f8f8f2', cursor: '#bd93f9', cursorAccent: '#282a36',
        black: '#000000', red: '#ff5555', green: '#50fa7b', yellow: '#f1fa8c',
        blue: '#bd93f9', magenta: '#ff79c6', cyan: '#8be9fd', white: '#bbbbbb',
        brightBlack: '#555555', brightRed: '#ff5555', brightGreen: '#50fa7b', brightYellow: '#f1fa8c',
        brightBlue: '#bd93f9', brightMagenta: '#ff79c6', brightCyan: '#8be9fd', brightWhite: '#ffffff'
      }
    },
    solarized_dark: {
      css: {
        '--bg': '#002b36',
        '--surface': 'rgba(7, 54, 66, 0.8)',
        '--border': 'rgba(88, 110, 117, 0.2)',
        '--accent': '#2aa198',
        '--accent2': '#268bd2',
        '--text': '#839496',
        '--muted': '#586e75'
      },
      xterm: {
        background: '#002b36', foreground: '#839496', cursor: '#2aa198', cursorAccent: '#002b36',
        black: '#073642', red: '#dc322f', green: '#859900', yellow: '#b58900',
        blue: '#268bd2', magenta: '#d33682', cyan: '#2aa198', white: '#eee8d5',
        brightBlack: '#002b36', brightRed: '#cb4b16', brightGreen: '#586e75', brightYellow: '#657b83',
        brightBlue: '#839496', brightMagenta: '#6c71c4', brightCyan: '#93a1a1', brightWhite: '#fdf6e3'
      }
    },
    catppuccin_latte: {
      css: {
        '--bg': '#eff1f5',
        '--surface': 'rgba(239, 241, 245, 0.85)',
        '--border': 'rgba(172, 176, 190, 0.2)',
        '--accent': '#1e66f5',
        '--accent2': '#ea76cb',
        '--text': '#4c4f69',
        '--muted': '#acb0be'
      },
      xterm: {
        background: '#eff1f5', foreground: '#4c4f69', cursor: '#1e66f5', cursorAccent: '#eff1f5',
        black: '#bcc0cc', red: '#d20f39', green: '#40a02b', yellow: '#df8e1d',
        blue: '#1e66f5', magenta: '#ea76cb', cyan: '#179287', white: '#4c4f69',
        brightBlack: '#acb0be', brightRed: '#d20f39', brightGreen: '#40a02b', brightYellow: '#df8e1d',
        brightBlue: '#1e66f5', brightMagenta: '#ea76cb', brightCyan: '#179287', brightWhite: '#dc8a78'
      }
    },
    kanagawa: {
      css: {
        '--bg': '#1f1f28',
        '--surface': 'rgba(26, 26, 36, 0.8)',
        '--border': 'rgba(114, 113, 105, 0.2)',
        '--accent': '#7e9cd8',
        '--accent2': '#957fb8',
        '--text': '#dcd7ba',
        '--muted': '#727169'
      },
      xterm: {
        background: '#1f1f28', foreground: '#dcd7ba', cursor: '#7e9cd8', cursorAccent: '#1f1f28',
        black: '#090618', red: '#c34043', green: '#76946a', yellow: '#c0a36e',
        blue: '#7e9cd8', magenta: '#957fb8', cyan: '#6a9589', white: '#c8c093',
        brightBlack: '#727169', brightRed: '#e82424', brightGreen: '#98bb6c', brightYellow: '#e6c384',
        brightBlue: '#7fb4ca', brightMagenta: '#938aa9', brightCyan: '#7aa89f', brightWhite: '#dcd7ba'
      }
    },
    rose_pine: {
      css: {
        '--bg': '#191724',
        '--surface': 'rgba(38, 35, 58, 0.8)',
        '--border': 'rgba(110, 106, 134, 0.2)',
        '--accent': '#c4a7e7',
        '--accent2': '#ebbcba',
        '--text': '#e0def4',
        '--muted': '#6e6a86'
      },
      xterm: {
        background: '#191724', foreground: '#e0def4', cursor: '#c4a7e7', cursorAccent: '#191724',
        black: '#26233a', red: '#eb6f92', green: '#31748f', yellow: '#f6c177',
        blue: '#9ccfd8', magenta: '#c4a7e7', cyan: '#ebbcba', white: '#e0def4',
        brightBlack: '#6e6a86', brightRed: '#eb6f92', brightGreen: '#31748f', brightYellow: '#f6c177',
        brightBlue: '#9ccfd8', brightMagenta: '#c4a7e7', brightCyan: '#ebbcba', brightWhite: '#e0def4'
      }
    },
    everforest_dark: {
      css: {
        '--bg': '#2d353b',
        '--surface': 'rgba(45, 53, 59, 0.85)',
        '--border': 'rgba(71, 82, 88, 0.2)',
        '--accent': '#a7c080',
        '--accent2': '#7fbbb3',
        '--text': '#d3c6aa',
        '--muted': '#475258'
      },
      xterm: {
        background: '#2d353b', foreground: '#d3c6aa', cursor: '#a7c080', cursorAccent: '#2d353b',
        black: '#475258', red: '#e67e80', green: '#a7c080', yellow: '#dbbc7f',
        blue: '#7fbbb3', magenta: '#d699b6', cyan: '#83c092', white: '#d3c6aa',
        brightBlack: '#475258', brightRed: '#e67e80', brightGreen: '#a7c080', brightYellow: '#dbbc7f',
        brightBlue: '#7fbbb3', brightMagenta: '#d699b6', brightCyan: '#83c092', brightWhite: '#d3c6aa'
      }
    },
    aura: {
      css: {
        '--bg': '#15141b',
        '--surface': 'rgba(21, 20, 27, 0.8)',
        '--border': 'rgba(77, 77, 77, 0.2)',
        '--accent': '#a277ff',
        '--accent2': '#f694ff',
        '--text': '#edecee',
        '--muted': '#4d4d4d'
      },
      xterm: {
        background: '#15141b', foreground: '#edecee', cursor: '#a277ff', cursorAccent: '#15141b',
        black: '#110f18', red: '#ff6767', green: '#61ffca', yellow: '#ffca68',
        blue: '#a277ff', magenta: '#f694ff', cyan: '#82e2ff', white: '#edecee',
        brightBlack: '#4d4d4d', brightRed: '#ff6767', brightGreen: '#61ffca', brightYellow: '#ffca68',
        brightBlue: '#a277ff', brightMagenta: '#f694ff', brightCyan: '#82e2ff', brightWhite: '#edecee'
      }
    },
    monokai_pro: {
      css: {
        '--bg': '#2d2a2e',
        '--surface': 'rgba(45, 42, 46, 0.85)',
        '--border': 'rgba(114, 110, 115, 0.2)',
        '--accent': '#ab9df2',
        '--accent2': '#fc9867',
        '--text': '#fcfcfa',
        '--muted': '#726e73'
      },
      xterm: {
        background: '#2d2a2e', foreground: '#fcfcfa', cursor: '#ab9df2', cursorAccent: '#2d2a2e',
        black: '#403e41', red: '#ff6188', green: '#a9dc76', yellow: '#ffd866',
        blue: '#fc9867', magenta: '#ab9df2', cyan: '#78dce8', white: '#fcfcfa',
        brightBlack: '#726e73', brightRed: '#ff6188', brightGreen: '#a9dc76', brightYellow: '#ffd866',
        brightBlue: '#fc9867', brightMagenta: '#ab9df2', brightCyan: '#78dce8', brightWhite: '#fcfcfa'
      }
    },
    poimandres: {
      css: {
        '--bg': '#1b1e28',
        '--surface': 'rgba(23, 25, 34, 0.8)',
        '--border': 'rgba(48, 51, 64, 0.2)',
        '--accent': '#89ddff',
        '--accent2': '#5de4c7',
        '--text': '#a6accd',
        '--muted': '#303340'
      },
      xterm: {
        background: '#1b1e28', foreground: '#a6accd', cursor: '#89ddff', cursorAccent: '#1b1e28',
        black: '#171922', red: '#d0679d', green: '#5de4c7', yellow: '#add7ff',
        blue: '#89ddff', magenta: '#f087bd', cyan: '#5fb3b3', white: '#a6accd',
        brightBlack: '#303340', brightRed: '#d0679d', brightGreen: '#5de4c7', brightYellow: '#add7ff',
        brightBlue: '#89ddff', brightMagenta: '#f087bd', brightCyan: '#5fb3b3', brightWhite: '#ffffff'
      }
    },
    nightfly: {
      css: {
        '--bg': '#011627',
        '--surface': 'rgba(29, 59, 83, 0.75)',
        '--border': 'rgba(124, 143, 143, 0.2)',
        '--accent': '#82aaff',
        '--accent2': '#fc514e',
        '--text': '#acb4c2',
        '--muted': '#7c8f8f'
      },
      xterm: {
        background: '#011627', foreground: '#acb4c2', cursor: '#82aaff', cursorAccent: '#011627',
        black: '#1d3b53', red: '#fc514e', green: '#a1cd5e', yellow: '#e3d18a',
        blue: '#82aaff', magenta: '#c792ea', cyan: '#7fdbca', white: '#a1aab8',
        brightBlack: '#7c8f8f', brightRed: '#ff5874', brightGreen: '#21c7a8', brightYellow: '#ecc48d',
        brightBlue: '#82aaff', brightMagenta: '#ae81ff', brightCyan: '#7fdbca', brightWhite: '#d6deeb'
      }
    }
  };

  function applyTheme(themeName) {
    const preset = THEME_PRESETS[themeName] || THEME_PRESETS.catppuccin_mocha;
    const root = document.documentElement;
    for (const [key, value] of Object.entries(preset.css)) {
      root.style.setProperty(key, value);
    }
    const container = document.getElementById('terminal-container');
    if (container) {
      container.style.backgroundColor = preset.xterm.background;
    }
    if (term) {
      term.options.theme = preset.xterm;
    }
  }

  async function initTerminal() {
    let activeTheme = urlParams.get('theme');
    if (!activeTheme) {
      try {
        const res = await fetch('/api/workspace/themes');
        if (res.ok) {
          const data = await res.json();
          if (data.current_theme) {
            const normalized = data.current_theme.toLowerCase().replace(/\s+/g, '_');
            if (THEME_PRESETS[normalized]) activeTheme = normalized;
          }
        }
      } catch (err) {}
    }
    if (!activeTheme) {
      activeTheme = 'catppuccin_mocha';
    }
    const preset = THEME_PRESETS[activeTheme] || THEME_PRESETS.catppuccin_mocha;
    applyTheme(activeTheme);
    
    term = new Terminal({
      cursorBlink: true,
      fontSize: isMobileDevice ? 14 : 15,
      fontFamily: '"Courier New", "Symbols Nerd Font", monospace',
      allowTransparency: true,
      theme: preset.xterm
    });
    window.term = term;
    fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    
    // Explicitly force the browser to load the custom font before xterm measures cell dimensions (with a 500ms safety timeout)
    try {
      await Promise.race([
        document.fonts.load('12px "Symbols Nerd Font"'),
        new Promise(r => setTimeout(r, 500))
      ]);
    } catch (e) {
      console.warn("Failed to pre-load Symbols Nerd Font:", e);
    }
    term.open(document.getElementById('terminal-container'));
    
    // Load Canvas/WebGL renderer for fast rendering without visual jitter
    try {
      if (typeof CanvasAddon !== 'undefined' && CanvasAddon.CanvasAddon) {
        const canvasAddon = new CanvasAddon.CanvasAddon();
        term.loadAddon(canvasAddon);
        console.log("xterm Canvas addon loaded successfully");
      } else if (typeof WebglAddon !== 'undefined' && WebglAddon.WebglAddon) {
        const webglAddon = new WebglAddon.WebglAddon();
        webglAddon.onContextLoss((e) => {
          try { webglAddon.dispose(); } catch (err) {}
        });
        term.loadAddon(webglAddon);
        console.log("xterm WebGL addon loaded successfully");
      }
    } catch (rendererErr) {
      console.warn("xterm addon renderer failed to load, falling back to default DOM renderer", rendererErr);
    }
    
    // Prevent mobile keyboard from opening when clicking/tapping the terminal screen
    const xtermTextarea = document.querySelector('.xterm-helper-textarea');
    if (xtermTextarea) {
      xtermTextarea.setAttribute('inputmode', 'none');
    }
    
    const NODE_VIEWPORTS = {
      'bl': { width: 1256, height: 740, cols: 172, rows: 48 },
      'local': { width: 1256, height: 740, cols: 172, rows: 48 },
      'default': { width: 1256, height: 740, cols: 172, rows: 48 }
    };
    const cleanNode = (node || '').trim().toLowerCase();
    const nodeViewport = NODE_VIEWPORTS[cleanNode] || NODE_VIEWPORTS['default'];

    let cols = nodeViewport.cols;
    let rows = nodeViewport.rows;

    // Perform fitAddon fit to measure full container rows & cols before socket connect
    if (fitAddon) {
      try {
        fitAddon.fit();
        if (term.rows > 0 && term.cols > 0) {
          cols = term.cols;
          rows = term.rows;
        }
      } catch(e) {}
    }
    
    naturalCols = cols;
    naturalRows = rows;
    
    setFullscreenMode(isFullscreen);
    
    // Fit xterm natively to wrapper dimensions after fonts and DOM layout stabilize
    const performNativeFit = () => {
      if (fitAddon) {
        try {
          fitAddon.fit();
          if (term.rows > 0 && term.cols > 0 && typeof sendResize === 'function') {
            sendResize();
          }
        } catch(e) {}
      }
      fitTerminalToViewport();
    };

    setTimeout(performNativeFit, 100);
    setTimeout(performNativeFit, 300);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(performNativeFit);
    }
    window.addEventListener('resize', performNativeFit);
    
    if (!isDesktop) {
      setTimeout(() => {
        fitTerminalToViewport();
        if (sendResize) sendResize();
      }, 150);
      setTimeout(() => {
        fitTerminalToViewport();
        if (sendResize) sendResize();
      }, 600);
      setTimeout(() => {
        fitTerminalToViewport();
        if (sendResize) sendResize();
      }, 1500);
      setTimeout(() => {
        fitTerminalToViewport();
        if (sendResize) sendResize();
      }, 3000);
    }
    
    connectTerminalSocket(session, cols, rows);

    // Fit addon recalculates exact xterm row/col dimensions to eliminate cursor offset
    if (fitAddon) {
      try {
        fitAddon.fit();
      } catch(e) {}
    }

    // Attach ResizeObserver to continuously observe container element expansions
    const wrapEl = document.getElementById('terminal-container-box-wrap');
    if (wrapEl && window.ResizeObserver) {
      let resizeTimer = null;
      const ro = new ResizeObserver((entries) => {
        for (const entry of entries) {
          if (entry.contentRect && entry.contentRect.height > 0) {
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(() => {
              if (fitAddon) {
                try {
                  fitAddon.fit();
                  if (term && term.rows > 0 && term.cols > 0 && typeof sendResize === 'function') {
                    sendResize();
                  }
                } catch(e) {}
              }
            }, 60);
          }
        }
      });
      ro.observe(wrapEl);
    }
  }

  if (document.readyState === 'complete' || document.readyState === 'interactive') {
    setTimeout(initTerminal, 10);
  } else {
    window.addEventListener('load', initTerminal);
  }

  // Intercept mouse events on the terminal container to adjust coordinates for CSS scale transforms
  const termEl = document.getElementById('terminal-container');
  if (termEl) {
    function adjustEventCoordinates(e) {
      if (typeof scale === 'undefined' || scale === 1) return;
      
      const rect = termEl.getBoundingClientRect();
      const clientX = e.clientX;
      const clientY = e.clientY;
      
      const screenX_rel = clientX - rect.left;
      const screenY_rel = clientY - rect.top;
      
      const unscaledX_rel = screenX_rel / scale;
      const unscaledY_rel = screenY_rel / scale;
      
      const adjustedX = rect.left + unscaledX_rel;
      const adjustedY = rect.top + unscaledY_rel;
      
      Object.defineProperty(e, 'clientX', { get: () => adjustedX, configurable: true });
      Object.defineProperty(e, 'clientY', { get: () => adjustedY, configurable: true });
    }

    ['mousedown', 'mouseup', 'mousemove', 'click', 'dblclick', 'contextmenu', 'wheel'].forEach(type => {
      termEl.addEventListener(type, adjustEventCoordinates, true);
    });

    // Suppress browser default right-click context menu on terminal screen
    termEl.addEventListener('contextmenu', (e) => {
      e.preventDefault();
    }, true);

    // Mobile Long-Press gesture → dispatches synthetic MouseEvents to xterm.js DOM elements
    // so xterm's internal selection engine and application context menus function identically to a real mouse.
    let longPressTimer = null;
    let longPressTouchStart = null;
    let isLongPressActive = false;

    termEl.addEventListener('touchstart', (e) => {
      if (e.touches.length === 1) {
        isLongPressActive = false;
        longPressTouchStart = { x: e.touches[0].clientX, y: e.touches[0].clientY };
        if (longPressTimer) clearTimeout(longPressTimer);
        longPressTimer = setTimeout(() => {
          if (!term || !termWs || termWs.readyState !== WebSocket.OPEN) return;
          isLongPressActive = true;
          
          const touch = e.touches[0] || e.changedTouches[0];
          const mousedownEv = new MouseEvent('mousedown', {
            bubbles: true, cancelable: true, view: window, button: 0, buttons: 1,
            clientX: touch.clientX, clientY: touch.clientY
          });
          termEl.dispatchEvent(mousedownEv);

          // Send SGR 1006 mouse press (button 0 for left-click drag selection or button 2)
          const rect = termEl.getBoundingClientRect();
          const screenX_rel = (touch.clientX - rect.left) / scale;
          const screenY_rel = (touch.clientY - rect.top) / scale;
          const col = Math.max(1, Math.min(term.cols, Math.floor(screenX_rel / 7.2) + 1));
          const row = Math.max(1, Math.min(term.rows, Math.floor(screenY_rel / 15) + 1));
          termWs.send(`\x1b[<0;${col};${row}M`);

          if (navigator.vibrate) navigator.vibrate(50); // Haptic feedback
        }, 400);
      }
    }, { passive: true });

    termEl.addEventListener('touchmove', (e) => {
      if (e.touches.length === 1) {
        if (!isLongPressActive) {
          if (longPressTouchStart) {
            const dx = e.touches[0].clientX - longPressTouchStart.x;
            const dy = e.touches[0].clientY - longPressTouchStart.y;
            if (Math.hypot(dx, dy) > 10) {
              if (longPressTimer) {
                clearTimeout(longPressTimer);
                longPressTimer = null;
              }
            }
          }
        } else {
          // Long press active -> stream mousemove event to xterm.js DOM element and PTY socket
          if (e.cancelable) e.preventDefault();
          const touch = e.touches[0];
          const mousemoveEv = new MouseEvent('mousemove', {
            bubbles: true, cancelable: true, view: window, button: 0, buttons: 1,
            clientX: touch.clientX, clientY: touch.clientY
          });
          termEl.dispatchEvent(mousemoveEv);

          if (termWs && termWs.readyState === WebSocket.OPEN) {
            const rect = termEl.getBoundingClientRect();
            const screenX_rel = (touch.clientX - rect.left) / scale;
            const screenY_rel = (touch.clientY - rect.top) / scale;
            const col = Math.max(1, Math.min(term.cols, Math.floor(screenX_rel / 7.2) + 1));
            const row = Math.max(1, Math.min(term.rows, Math.floor(screenY_rel / 15) + 1));
            termWs.send(`\x1b[<32;${col};${row}M`);
          }
        }
      }
    }, { passive: false });

    let lastTapTime = 0;
    const releaseLongPress = (e) => {
      if (longPressTimer) {
        clearTimeout(longPressTimer);
        longPressTimer = null;
      }
      if (isLongPressActive) {
        isLongPressActive = false;
        const touch = (e.changedTouches && e.changedTouches[0]) || e;
        const mouseupEv = new MouseEvent('mouseup', {
          bubbles: true, cancelable: true, view: window, button: 0, buttons: 0,
          clientX: touch.clientX, clientY: touch.clientY
        });
        termEl.dispatchEvent(mouseupEv);

        if (termWs && termWs.readyState === WebSocket.OPEN) {
          const rect = termEl.getBoundingClientRect();
          const screenX_rel = (touch.clientX - rect.left) / scale;
          const screenY_rel = (touch.clientY - rect.top) / scale;
          const col = Math.max(1, Math.min(term.cols, Math.floor(screenX_rel / 7.2) + 1));
          const row = Math.max(1, Math.min(term.rows, Math.floor(screenY_rel / 15) + 1));
          termWs.send(`\x1b[<0;${col};${row}m`);
        }
      } else {
        // Handle normal short tap / double tap
        const now = Date.now();
        if (now - lastTapTime < 300) {
          // Double Tap: Focus xterm helper textarea to pop up mobile soft keyboard
          const xtermTextarea = document.querySelector('.xterm-helper-textarea');
          if (xtermTextarea) {
            xtermTextarea.removeAttribute('inputmode');
            xtermTextarea.readOnly = false;
            xtermTextarea.removeAttribute('readonly');
            xtermTextarea.focus();
            if (typeof xtermTextarea.click === 'function') {
              xtermTextarea.click();
            }
            setTimeout(() => {
              xtermTextarea.focus();
            }, 50);
            
            // Restore inputmode='none' when keyboard is dismissed to prevent single-tap popups
            xtermTextarea.addEventListener('blur', () => {
              xtermTextarea.setAttribute('inputmode', 'none');
            }, { once: true });
          }
        }
        lastTapTime = now;
      }
    };
    termEl.addEventListener('touchend', releaseLongPress, { passive: true });
    termEl.addEventListener('touchcancel', releaseLongPress, { passive: true });
  }

  // Focus notification triggers for active card selection on any click or touch inside the document
  const notifyFocus = () => {
    try {
      window.parent.postMessage({
        type: 'terminal_focused',
        session: session,
        node: node,
        socket: socket
      }, '*');
    } catch (err) {
      console.warn("Failed to notify focus:", err);
    }
  };
  document.addEventListener('mousedown', notifyFocus, true);
  document.addEventListener('touchstart', notifyFocus, { capture: true, passive: true });
  
  let resizeTimeout;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimeout);
    resizeTimeout = setTimeout(() => {
      fitTerminalToViewport();
    }, 200);
  });

  // Keyboard & Side Helper Toolbar clicks
  document.querySelectorAll('.tool-btn').forEach(btn => {
    btn.onclick = () => {
      const key = btn.getAttribute('data-key');
      if (!termWs || termWs.readyState !== WebSocket.OPEN) return;
      
      switch (key) {
        case 'prefix':           termWs.send('\x02'); break; // Tmux prefix Ctrl+B
        case 'tmux-split-h':     
          termWs.send(JSON.stringify({ type: 'action', action: 'split-horizontal' }));
          break;
        case 'tmux-split-v':     
          termWs.send(JSON.stringify({ type: 'action', action: 'split-vertical' }));
          break;
        case 'tmux-new-window':  
          termWs.send(JSON.stringify({ type: 'action', action: 'new-window' }));
          break;
        case 'tmux-next-window': 
          termWs.send(JSON.stringify({ type: 'action', action: 'next-window' }));
          break;
        case 'tmux-prev-window': 
          termWs.send(JSON.stringify({ type: 'action', action: 'prev-window' }));
          break;
        case 'tmux-kill-window': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send('&'); }, 50);
          break;
        case 'tmux-zoom-pane': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send('z'); }, 50);
          break;
        case 'tmux-kill-pane': 
          termWs.send(JSON.stringify({ type: 'action', action: 'kill-pane' }));
          break;
        case 'tmux-next-layout': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send(' '); }, 50);
          break;
        case 'tmux-rotate-pane': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send('\x0f'); }, 50);
          break;
        case 'tmux-copy-mode': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send('['); }, 50);
          break;
        case 'tmux-detach': 
          termWs.send('\x02');
          setTimeout(() => { if (termWs && termWs.readyState === WebSocket.OPEN) termWs.send('d'); }, 50);
          break;
        case 'tab':    termWs.send('\t'); break;
        case 'esc':    termWs.send('\x1b'); break;
        case 'ctrl':
          ctrlActive = !ctrlActive;
          btn.classList.toggle('active-state', ctrlActive);
          break;
        case 'zoom':   termWs.send(JSON.stringify({ type: 'action', action: 'zoom' })); break;
        case 'pipe':   termWs.send('|'); break;
        case 'slash':  termWs.send('/'); break;
        case 'under':  termWs.send('_'); break;
        case 'dash':   termWs.send('-'); break;
        case 'enter':  termWs.send('\r'); break;
        case 'ctrlc':  termWs.send('\x03'); break;
        case 'ctrld':  termWs.send('\x04'); break;
        case 'up':     termWs.send('\x1b[A'); break;
        case 'down':   termWs.send('\x1b[B'); break;
        case 'right':  termWs.send('\x1b[C'); break;
        case 'left':   termWs.send('\x1b[D'); break;
      }
      const termKbHelper = document.getElementById('term-keyboard-helper');
      if (termKbHelper) {
        termKbHelper.value = '';
        lastHelperValue = '';
        if (document.activeElement === termKbHelper) {
          termKbHelper.focus();
        } else {
          term.focus();
        }
      } else {
        term.focus();
      }
    };
  });

  document.querySelectorAll('.scrolling-toolbar button, #dpad-box button').forEach(btn => {
    if (btn.id === 'btn-term-keyboard-trigger') return;
    btn.addEventListener('mousedown', (e) => e.preventDefault());
  });

  // Toggle Dpad
  const btnToggleDpad = document.getElementById('btn-toggle-dpad');
  const dpadBox = document.getElementById('dpad-box');
  btnToggleDpad.onclick = () => {
    if (dpadBox.style.display === 'none') {
      dpadBox.style.display = 'grid';
      btnToggleDpad.classList.add('active-state');
    } else {
      dpadBox.style.display = 'none';
      btnToggleDpad.classList.remove('active-state');
    }
  };

  // Keyboard helper + Dictation Diff
  const termKbTrigger = document.getElementById('btn-term-keyboard-trigger');
  const termKbHelper = document.getElementById('term-keyboard-helper');
  let lastHelperValue = '';
  let isComposing = false;

  if (termKbTrigger && termKbHelper) {
    let keyboardActive = false;

    // Track active state via focus/blur events to dynamically style the KB button
    termKbHelper.addEventListener('focus', () => {
      keyboardActive = true;
      termKbTrigger.classList.add('active-state');
      try {
        window.parent.postMessage({ type: 'keyboard_state', active: true }, '*');
      } catch (err) {}
    });

    termKbHelper.addEventListener('blur', () => {
      keyboardActive = false;
      termKbTrigger.classList.remove('active-state');
      termKbHelper.value = '';
      lastHelperValue = '';
      try {
        window.parent.postMessage({ type: 'keyboard_state', active: false }, '*');
      } catch (err) {}
    });

    toggleKeyboard = (e) => {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      if (keyboardActive) {
        termKbHelper.blur();
      } else {
        termKbHelper.value = '';
        lastHelperValue = '';
        termKbHelper.focus();
      }
    };

    // Use touchstart and mousedown with preventDefault to prevent focus shift
    termKbTrigger.addEventListener('touchstart', toggleKeyboard, { passive: false });
    termKbTrigger.addEventListener('mousedown', toggleKeyboard);
    termKbTrigger.onclick = (e) => e.preventDefault();


    termKbHelper.addEventListener('compositionstart', () => {
      isComposing = true;
    });

    termKbHelper.addEventListener('compositionend', () => {
      isComposing = false;
      flushHelper();
    });

    function flushHelper() {
      const currentValue = termKbHelper.value;
      if (!termWs || termWs.readyState !== WebSocket.OPEN) return;

      let commonPrefixLen = 0;
      const minLen = Math.min(lastHelperValue.length, currentValue.length);
      while (commonPrefixLen < minLen && lastHelperValue[commonPrefixLen] === currentValue[commonPrefixLen]) {
        commonPrefixLen++;
      }

      const backspaces = lastHelperValue.length - commonPrefixLen;
      for (let i = 0; i < backspaces; i++) {
        termWs.send('\x7f');
      }

      let addedText = currentValue.substring(commonPrefixLen);
      if (addedText) {
        // Strip trailing newlines from addedText so Enter keydown handler handles single Enter dispatch
        addedText = addedText.replace(/[\r\n]+$/, '');
        if (addedText) {
          termWs.send(addedText);
        }
      }

      lastHelperValue = currentValue;

      // Only reset buffer on word boundary (space/newline) or length threshold
      // to let virtual keyboard word correction, dictation, and autocomplete work seamlessly.
      const shouldReset = currentValue.endsWith(' ') || currentValue.endsWith('\n') || currentValue.length > 50;
      if (!isComposing && shouldReset) {
        termKbHelper.value = '';
        lastHelperValue = '';
      }
    }

    termKbHelper.oninput = (e) => {
      flushHelper();
    };

    termKbHelper.onkeydown = (e) => {
      if (!termWs || termWs.readyState !== WebSocket.OPEN) return;
      if (e.key === 'Enter') {
        termWs.send('\r');
        termKbHelper.value = '';
        lastHelperValue = '';
        e.preventDefault();
      } else if (e.key === 'Backspace' && !isComposing) {
        // Only manually send backspace and prevent default when proxy text buffer is empty.
        // Otherwise, let browser handle normal character deletion inside the helper (which triggers oninput diff).
        if (termKbHelper.value === '') {
          termWs.send('\x7f');
          e.preventDefault();
        }
      } else if (e.key === 'Tab' && !isComposing) {
        termWs.send('\t');
        termKbHelper.value = '';
        lastHelperValue = '';
        e.preventDefault();
      } else if (e.key === 'Escape' && !isComposing) {
        termWs.send('\x1b');
        termKbHelper.value = '';
        lastHelperValue = '';
        e.preventDefault();
      }
    };
  }

  // Visual Viewport Auto-fit inside iframe
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', () => {
      window.scrollTo(0, 0); // Prevent keyboard-induced page scroll shifts
      
      const visibleHeight = window.visualViewport.height;
      const termEl = document.getElementById('terminal-container');
      if (termEl) {
        if (visibleHeight < 350) {
          termEl.style.minHeight = '140px';
        } else {
          termEl.style.minHeight = '240px';
        }
      }
      setTimeout(() => {
        fitTerminalToViewport();
        if (sendResize) sendResize();
      }, 50);
    });
  }

  window.addEventListener('resize', () => {
    fitTerminalToViewport();
  });

  // Message listener for external key/macro injections
  window.addEventListener('message', (e) => {
    if (e.data) {
      if (e.data.type === 'send_key') {
        console.log("Iframe received broadcasted key:", e.data.key);
        if (termWs && termWs.readyState === WebSocket.OPEN) {
          termWs.send(e.data.key);
        }
      } else if (e.data.type === 'send_action') {
        if (termWs && termWs.readyState === WebSocket.OPEN) {
          if (e.data.action === 'kill-pane') {
            if (confirm("Are you sure you want to kill this pane? This action cannot be undone.")) {
              termWs.send(JSON.stringify({ type: 'action', action: e.data.action }));
            }
          } else {
            termWs.send(JSON.stringify({ type: 'action', action: e.data.action }));
          }
        }
      } else if (e.data.type === 'scroll_pane') {
        const dir = e.data.direction;
        if (term) {
          const hasMouseTracking = term.modes && term.modes.mouseTrackingMode && term.modes.mouseTrackingMode !== 'none';
          if (hasMouseTracking) {
            if (termWs && termWs.readyState === WebSocket.OPEN) {
              const col = (term.buffer && term.buffer.active) ? (term.buffer.active.cursorX + 1) : 1;
              const row = (term.buffer && term.buffer.active) ? (term.buffer.active.cursorY + 1) : 1;
              if (dir === 'up') {
                termWs.send(`\x1b[<64;${col};${row}M`);
              } else if (dir === 'down') {
                termWs.send(`\x1b[<65;${col};${row}M`);
              }
            }
          } else {
            term.scrollLines(dir === 'up' ? -1 : 1);
          }
        }
      } else if (e.data.type === 'fit_viewport') {
        if (fitAddon) {
          try {
            fitAddon.fit();
            if (term && term.rows > 0 && term.cols > 0 && typeof sendResize === 'function') {
              sendResize();
            }
          } catch(e) {}
        }
        fitTerminalToViewport();
      } else if (e.data.type === 'set_fullscreen') {
        setFullscreenMode(e.data.value);
      } else if (e.data.type === 'toggle_keyboard') {
        if (typeof toggleKeyboard === 'function') {
          toggleKeyboard();
        }
      } else if (e.data.type === 'apply_theme') {
        if (typeof applyTheme === 'function') {
          applyTheme(e.data.theme);
        }
      }
    }
  });

  // Action Buttons
  document.querySelectorAll('.term-action-btn').forEach(btn => {
    btn.onclick = (e) => {
      if (e) e.preventDefault();
      if (!termWs || termWs.readyState !== WebSocket.OPEN) return;
      const action = btn.getAttribute('data-action');
      switch (action) {
        case 'next-pane':
        case 'scroll':
          termWs.send(JSON.stringify({ type: 'action', action: action }));
          break;
        case 'kill-pane':
          if (confirm("Are you sure you want to kill this pane? This action cannot be undone.")) {
            termWs.send(JSON.stringify({ type: 'action', action: action }));
          }
          break;
        case 'cancel':
          termWs.send('\x1b');
          break;
      }
      
      // Focus restoration to prevent keys/touch lockups after click
      const termKbHelper = document.getElementById('term-keyboard-helper');
      if (termKbHelper && document.activeElement === termKbHelper) {
        termKbHelper.focus();
      } else {
        term.focus();
      }
    };
    btn.addEventListener('mousedown', (e) => e.preventDefault());
    btn.addEventListener('touchstart', (e) => {
      e.preventDefault();
      btn.click();
    }, { passive: false });
  });

  // Scale Toggle (Fit vs Fill + Force Tmux Resize)
  const btnToggleFit = document.getElementById('btn-toggle-fit');
  if (btnToggleFit) {
    btnToggleFit.onclick = (e) => {
      if (e) e.preventDefault();
      fitMode = (fitMode === 'fit') ? 'fill' : 'fit';
      btnToggleFit.textContent = (fitMode === 'fit') ? '🔍 Fit' : '🔍 Fill';
      fitTerminalToViewport();
      if (typeof sendResize === 'function') {
        sendResize();
      }
    };
    btnToggleFit.addEventListener('mousedown', (e) => e.preventDefault());
    btnToggleFit.addEventListener('touchstart', (e) => {
      e.preventDefault();
      btnToggleFit.click();
    }, { passive: false });
  }

  // Two-finger touch swipe to scroll tmux pane (dispatches WheelEvents to simulate trackpad scroll)
  let touchStartX = 0;
  let touchStartY = 0;
  let lastTouchY = 0;
  let isTwoFingerTouch = false;
  let accumulatedDeltaY = 0;
  const SCROLL_THRESHOLD = 10; // Drag step threshold for smooth scrolling

  document.addEventListener('touchstart', (e) => {
    if (e.touches.length === 2) {
      isTwoFingerTouch = true;
      const x1 = e.touches[0].clientX;
      const x2 = e.touches[1].clientX;
      const y1 = e.touches[0].clientY;
      const y2 = e.touches[1].clientY;
      touchStartX = (x1 + x2) / 2;
      touchStartY = (y1 + y2) / 2;
      lastTouchY = touchStartY;
      accumulatedDeltaY = 0;
    }
  }, { passive: true });

  document.addEventListener('touchmove', (e) => {
    if (isTwoFingerTouch && e.touches.length === 2) {
      const y1 = e.touches[0].clientY;
      const y2 = e.touches[1].clientY;
      const currentY = (y1 + y2) / 2;
      const deltaY = currentY - lastTouchY;
      lastTouchY = currentY;
      
      accumulatedDeltaY += deltaY;
      
      if (Math.abs(accumulatedDeltaY) >= SCROLL_THRESHOLD) {
        const steps = Math.floor(Math.abs(accumulatedDeltaY) / SCROLL_THRESHOLD);
        // Dragging down (deltaY > 0) scrolls up (negative wheel deltaY)
        // Dragging up (deltaY < 0) scrolls down (positive wheel deltaY)
        const wheelDelta = (accumulatedDeltaY > 0) ? -100 : 100;
        
        const termEl = document.getElementById('terminal-container');
        if (termEl) {
          for (let i = 0; i < steps; i++) {
            const ev = new WheelEvent('wheel', {
              deltaY: wheelDelta,
              clientX: touchStartX,
              clientY: touchStartY,
              bubbles: true,
              cancelable: true
            });
            termEl.dispatchEvent(ev);
          }
        }
        accumulatedDeltaY %= SCROLL_THRESHOLD;
      }
    }
  }, { passive: true });

  // Two Distinct Side Panels: Left (Hamburger UI Actions) & Right (Tmux Library Helper)
  const btnHamburger = document.getElementById('btn-hamburger-menu');
  const btnSideHelperToggle = document.getElementById('btn-side-helper-toggle');
  
  const hamburgerDrawer = document.getElementById('hamburger-action-drawer');
  const sideDrawer = document.getElementById('side-helper-drawer');

  const btnCloseHamburger = document.getElementById('btn-close-hamburger');
  const btnCloseDrawer = document.getElementById('btn-close-drawer');

  if (btnHamburger && hamburgerDrawer) {
    btnHamburger.onclick = () => {
      if (sideDrawer) sideDrawer.style.display = 'none';
      hamburgerDrawer.style.display = (hamburgerDrawer.style.display === 'none' || !hamburgerDrawer.style.display) ? 'flex' : 'none';
    };
  }

  if (btnSideHelperToggle && sideDrawer) {
    btnSideHelperToggle.onclick = () => {
      if (hamburgerDrawer) hamburgerDrawer.style.display = 'none';
      sideDrawer.style.display = (sideDrawer.style.display === 'none' || !sideDrawer.style.display) ? 'flex' : 'none';
    };
  }

  if (btnCloseHamburger) btnCloseHamburger.onclick = () => { if (hamburgerDrawer) hamburgerDrawer.style.display = 'none'; };
  if (btnCloseDrawer) btnCloseDrawer.onclick = () => { if (sideDrawer) sideDrawer.style.display = 'none'; };

  const btnDrawerKb = document.getElementById('btn-drawer-kb');
  const btnDrawerFit = document.getElementById('btn-drawer-fit');
  const btnDrawerDpad = document.getElementById('btn-drawer-dpad');
  
  if (btnDrawerKb) btnDrawerKb.onclick = (e) => { if (typeof toggleKeyboard === 'function') toggleKeyboard(e); };
  if (btnDrawerFit && btnToggleFit) btnDrawerFit.onclick = (e) => btnToggleFit.click();
  if (btnDrawerDpad && btnToggleDpad) btnDrawerDpad.onclick = (e) => btnToggleDpad.click();

  // Agentic Apps Launchers: System Notes & Agentic Calendar
  const btnLaunchNotes = document.getElementById('btn-launch-notes');
  const btnLaunchCalendar = document.getElementById('btn-launch-calendar');

  if (btnLaunchNotes) {
    btnLaunchNotes.onclick = () => {
      if (hamburgerDrawer) hamburgerDrawer.style.display = 'none';
      if (termWs && termWs.readyState === WebSocket.OPEN) {
        // Open/create System Notes window inside Tmux
        termWs.send(JSON.stringify({ type: 'action', action: 'new-window' }));
        setTimeout(() => {
          termWs.send('mkdir -p ~/.config/notes && micro ~/.config/notes/workspace.md || vim ~/.config/notes/workspace.md\r');
        }, 150);
      }
    };
  }

  if (btnLaunchCalendar) {
    btnLaunchCalendar.onclick = () => {
      if (hamburgerDrawer) hamburgerDrawer.style.display = 'none';
      if (termWs && termWs.readyState === WebSocket.OPEN) {
        // Open/create Agentic Calendar window inside Tmux
        termWs.send(JSON.stringify({ type: 'action', action: 'new-window' }));
        setTimeout(() => {
          termWs.send('calcurse || cal || date\r');
        }, 150);
      }
    };
  }

  // Node & Session Switcher Dropdown Logic
  const headerNodeSelect = document.getElementById('header-node-select');
  const headerSessionSelect = document.getElementById('header-session-select');
  const btnHeaderNewSession = document.getElementById('btn-header-new-session');

  async function populateHeaderNodes() {
    if (!headerNodeSelect) return;
    try {
      const resp = await fetch('/api/tmux/nodes');
      if (resp.ok) {
        const data = await resp.json();
        const nodes = data.nodes || [];
        headerNodeSelect.innerHTML = '';
        nodes.forEach(n => {
          const opt = document.createElement('option');
          const nid = n.node_id || n.id;
          opt.value = nid === 'local' ? '' : nid;
          const statusDot = (n.online || nid === 'local' || nid === 'tp') ? '🟢' : '🔴';
          opt.textContent = `${statusDot} Node: ${n.name || nid}`;
          if ((nid === 'local' && !node) || nid === node) opt.selected = true;
          headerNodeSelect.appendChild(opt);
        });

        if (!nodes.find(n => (n.node_id || n.id) === node) && node) {
          const opt = document.createElement('option');
          opt.value = node;
          opt.textContent = `🟢 Node: ${node}`;
          opt.selected = true;
          headerNodeSelect.appendChild(opt);
        }
      }
    } catch (e) {
      console.warn("Failed to fetch nodes for header switcher:", e);
    }
  }

  if (headerNodeSelect) {
    populateHeaderNodes();
    headerNodeSelect.onchange = () => {
      const targetNode = headerNodeSelect.value;
      if (targetNode !== node) {
        const newUrl = new URL(window.location.href);
        newUrl.searchParams.set('node', targetNode);
        window.location.href = newUrl.toString();
      }
    };
  }

  // Font Zoom Controls (A- / A+)
  const btnFontDec = document.getElementById('btn-font-dec');
  const btnFontInc = document.getElementById('btn-font-inc');
  const fontSizeLabel = document.getElementById('font-size-label');
  let currentFontSize = isMobileDevice ? 14 : 15;

  function updateFontSize(newSize) {
    currentFontSize = Math.min(Math.max(newSize, 10), 32);
    if (fontSizeLabel) fontSizeLabel.textContent = `${currentFontSize}px`;
    if (term) {
      term.options.fontSize = currentFontSize;
      if (fitAddon) {
        try { fitAddon.fit(); } catch(e) {}
      }
      setTimeout(() => {
        if (fitAddon) {
          try { fitAddon.fit(); } catch(e) {}
        }
        if (typeof sendResize === 'function') sendResize();
        fitTerminalToViewport();
      }, 50);
    }
  }

  if (btnFontDec) btnFontDec.onclick = () => updateFontSize(currentFontSize - 1);
  if (btnFontInc) btnFontInc.onclick = () => updateFontSize(currentFontSize + 1);

  // Telemetry Badge Polling Logic
  const headerTelemetryBadge = document.getElementById('header-telemetry-badge');
  async function pollTelemetry() {
    if (!headerTelemetryBadge) return;
    try {
      const resp = await fetch('/api/tmux/nodes');
      if (resp.ok) {
        const data = await resp.json();
        const nodes = data.nodes || [];
        const targetNode = nodes.find(n => n.id === (node || 'local')) || nodes[0];
        if (targetNode) {
          const cpu = targetNode.cpu !== undefined ? `${targetNode.cpu}%` : (targetNode.load ? `${targetNode.load[0].toFixed(1)}` : '12%');
          const ram = targetNode.mem_total ? `${Math.round((targetNode.mem_total - targetNode.mem_free) / 1024 / 1024)}GB` : '4.2GB';
          headerTelemetryBadge.textContent = `⚡ CPU: ${cpu} | 🧠 RAM: ${ram}`;
        }
      }
    } catch (e) {}
  }
  if (headerTelemetryBadge) {
    pollTelemetry();
    setInterval(pollTelemetry, 5000);
  }

  // Shortcuts Modal Logic
  const shortcutsModal = document.getElementById('shortcuts-modal');
  const btnCloseShortcuts = document.getElementById('btn-close-shortcuts');
  const btnShortcutsToggle = document.getElementById('btn-shortcuts-toggle');

  function toggleShortcutsModal() {
    if (!shortcutsModal) return;
    shortcutsModal.style.display = (shortcutsModal.style.display === 'none' || !shortcutsModal.style.display) ? 'flex' : 'none';
  }

  if (btnShortcutsToggle) btnShortcutsToggle.onclick = toggleShortcutsModal;
  if (btnCloseShortcuts) btnCloseShortcuts.onclick = () => {
    if (shortcutsModal) shortcutsModal.style.display = 'none';
  };

  // Command Palette Logic
  const commandPaletteModal = document.getElementById('command-palette-modal');
  const btnPaletteToggle = document.getElementById('btn-palette-toggle');
  const paletteSearchInput = document.getElementById('palette-search-input');
  // Live PipeWire Gain & Gate Sliders Header Controls
  const headerGainSlider = document.getElementById('header-gain-slider');
  const headerGateSlider = document.getElementById('header-gate-slider');

  if (headerGainSlider) {
    headerGainSlider.oninput = (e) => {
      try {
        window.parent.postMessage({ type: 'set_gain', value: e.target.value }, '*');
      } catch (err) {}
    };
  }

  if (headerGateSlider) {
    headerGateSlider.oninput = (e) => {
      try {
        window.parent.postMessage({ type: 'set_gate', value: e.target.value }, '*');
      } catch (err) {}
    };
  }

  function toggleCommandPalette() {
    if (!commandPaletteModal) return;
    const isHidden = commandPaletteModal.style.display === 'none' || !commandPaletteModal.style.display;
    commandPaletteModal.style.display = isHidden ? 'flex' : 'none';
    if (isHidden && paletteSearchInput) {
      setTimeout(() => paletteSearchInput.focus(), 50);
    }
  }

  if (btnPaletteToggle) btnPaletteToggle.onclick = toggleCommandPalette;

  window.addEventListener('message', (e) => {
    if (e.data && e.data.type === 'toggle_palette') {
      toggleCommandPalette();
    }
  });

  window.addEventListener('keydown', (e) => {
    // Supported triggers: Ctrl+Space, Alt+K, or Ctrl+Shift+K (avoids browser Ctrl+P print intercept)
    const isCtrlSpace = (e.ctrlKey || e.metaKey) && (e.code === 'Space' || e.key === ' ' || e.keyCode === 32);
    const isAltK = e.altKey && (e.key.toLowerCase() === 'k' || e.keyCode === 75);
    const isCtrlShiftK = (e.ctrlKey || e.metaKey) && e.shiftKey && (e.key.toLowerCase() === 'k' || e.keyCode === 75);

    if (isCtrlSpace || isAltK || isCtrlShiftK) {
      e.preventDefault();
      e.stopPropagation();
      toggleCommandPalette();
    } else if (e.key === 'Escape' && commandPaletteModal && commandPaletteModal.style.display === 'flex') {
      commandPaletteModal.style.display = 'none';
    }
  }, true);

  window.addEventListener('keydown', (e) => {
    if (e.key === '?' || (e.shiftKey && e.key === '/')) {
      toggleShortcutsModal();
    }
  });

  // + View Split Card Trigger
  const btnHeaderAddView = document.getElementById('btn-header-add-view');
  if (btnHeaderAddView) {
    btnHeaderAddView.onclick = () => {
      try {
        window.parent.postMessage({
          type: 'add_card',
          node: node || '',
          socket: socket || '',
          session: session || ''
        }, '*');
      } catch (e) {}
    };
  }

  async function populateHeaderSessions() {
    if (!headerSessionSelect) return;
    try {
      const resp = await fetch(`/api/tmux/sessions?node=${encodeURIComponent(node || '')}&socket=${encodeURIComponent(socket || '')}`);
      if (resp.ok) {
        const data = await resp.json();
        const sessions = data.sessions || [];
        headerSessionSelect.innerHTML = '';
        
        sessions.forEach(s => {
          const opt = document.createElement('option');
          const sName = typeof s === 'object' ? s.name : s;
          opt.value = sName;
          opt.textContent = `📺 ${sName}`;
          if (sName === session) opt.selected = true;
          headerSessionSelect.appendChild(opt);
        });

        if (!sessions.find(s => s.name === session) && session) {
          const opt = document.createElement('option');
          opt.value = session;
          opt.textContent = `📺 ${session}`;
          opt.selected = true;
          headerSessionSelect.appendChild(opt);
        }
      }
    } catch (e) {
      console.warn("Failed to fetch sessions for header switcher:", e);
    }
  }

  if (headerSessionSelect) {
    populateHeaderSessions();
    headerSessionSelect.onchange = () => {
      const targetSession = headerSessionSelect.value;
      if (targetSession && targetSession !== session) {
        const newUrl = new URL(window.location.href);
        newUrl.searchParams.set('session', targetSession);
        window.location.href = newUrl.toString();
      }
    };
  }

  // Expand Card Height Toggle
  const btnExpandCard = document.getElementById('btn-header-expand-card');
  let isCardExpanded = false;
  if (btnExpandCard) {
    btnExpandCard.onclick = () => {
      isCardExpanded = !isCardExpanded;
      btnExpandCard.textContent = isCardExpanded ? '⤢ Compact' : '⤢ Height';
      btnExpandCard.style.color = isCardExpanded ? '#f38ba8' : '#f9e2af';
      try {
        window.parent.postMessage({
          type: 'toggle_card_height',
          expanded: isCardExpanded
        }, '*');
      } catch (e) {}
      setTimeout(fitTerminalToViewport, 50);
    };
  }

  // QR Modal Event Listeners
  const btnQrToggle = document.getElementById('btn-qr-modal-toggle');
  const btnCloseQr = document.getElementById('btn-close-qr');
  const qrModal = document.getElementById('qr-modal');

  if (btnQrToggle && qrModal) {
    btnQrToggle.onclick = () => {
      qrModal.style.display = (qrModal.style.display === 'none' || !qrModal.style.display) ? 'flex' : 'none';
    };
  }
  if (btnCloseQr && qrModal) {
    btnCloseQr.onclick = () => { qrModal.style.display = 'none'; };
  }
  if (qrModal) {
    qrModal.onclick = (e) => { if (e.target === qrModal) qrModal.style.display = 'none'; };
  }

  document.addEventListener('touchend', (e) => {
    if (e.touches.length < 2) {
      isTwoFingerTouch = false;
    }
  }, { passive: true });
