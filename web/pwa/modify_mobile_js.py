import re

with open("/home/super/Work/unix-hub/ui-web-portal/web/static/js/mobile.js", "r") as f:
    content = f.read()

# 1. Add socketSel variable
content = content.replace("const sessionSel = document.getElementById('unified-session-select');", 
                          "const socketSel = document.getElementById('unified-socket-select');\n  const sessionSel = document.getElementById('unified-session-select');")
content = content.replace("if (!nodeSel || !profileSel || !sessionSel || !windowSel || !paneSel) return;",
                          "if (!nodeSel || !profileSel || !socketSel || !sessionSel || !windowSel || !paneSel) return;")
content = content.replace("sessionSel.disabled = true;", "socketSel.disabled = true;\n  sessionSel.disabled = true;")
content = content.replace("sessionSel.disabled = false;", "socketSel.disabled = false;\n    sessionSel.disabled = false;")

# 2. Populate Socket dropdown before Sessions
pattern_sockets = re.compile(r'(// 3\. Filter and populate Sessions dropdown for the selected Profile)', re.DOTALL)
new_sockets = r"""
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

    \1"""
content = pattern_sockets.sub(new_sockets, content)

# 3. Use socketSessions instead of sessions for profile filtering
content = content.replace("let profileSessions = sessions.filter(s =>", "let profileSessions = socketSessions.filter(s =>")
content = content.replace("profileSessions = sessions;", "profileSessions = socketSessions;")
content = content.replace("sessionSel.innerHTML = profileSessions.map(s => `<option value=\"${s.name}:${s.socket}\">${s.name} (${s.socket})</option>`).join('');", 
                          "sessionSel.innerHTML = profileSessions.map(s => `<option value=\"${s.name}\">${s.name}</option>`).join('');")

content = content.replace("const finalSession = card.session || activeSessionName || (sessions[0] ? sessions[0].name : '');",
                          "const finalSession = card.session || activeSessionName || (socketSessions[0] ? socketSessions[0].name : '');")

content = content.replace("const finalSocket = card.socket || activeSocketName || 'lte';", "")
content = content.replace("sessionSel.value = finalSession ? (finalSession + ':' + finalSocket) : '';", "sessionSel.value = finalSession || '';")
content = content.replace("card.socket = finalSocket;", "")

# 4. Add change event listener for socketSel
pattern_listeners = re.compile(r"(nodeSel\.addEventListener\('change', async \(e\) => \{.*?\}\);)", re.DOTALL)
new_listeners = r"""\1

  socketSel.addEventListener('change', async (e) => {
    if (terminalCards[activeCardId]) {
      const card = terminalCards[activeCardId];
      card.socket = e.target.value;
      card.session = ''; // Reset session when socket changes
      await syncSocketsAndSessionsForActiveCard();
      await updateVoiceTarget(card.node, card.socket, card.session);
      updateCardIframe(activeCardId);
    }
  });"""
content = pattern_listeners.sub(new_listeners, content)

with open("/home/super/Work/unix-hub/ui-web-portal/web/static/js/mobile.js", "w") as f:
    f.write(content)
