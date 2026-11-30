import re

with open("/home/super/Work/unix-hub/ui-web-portal/web/static/js/mobile.js", "r") as f:
    content = f.read()

js_code = """
  // Management Panel Listeners
  const btnToggleManage = document.getElementById('btn-toggle-manage');
  const managePanel = document.getElementById('unified-management-panel');
  if (btnToggleManage && managePanel) {
    btnToggleManage.addEventListener('click', () => {
      managePanel.style.display = managePanel.style.display === 'none' ? 'flex' : 'none';
    });
  }

  async function performTmuxManageAction(action, targetName = "") {
    if (!activeCardId || !terminalCards[activeCardId]) return;
    const card = terminalCards[activeCardId];
    try {
      const resp = await fetch('/api/tmux/manage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action,
          node: card.node,
          socket: card.socket || "default",
          session: card.session,
          target_name: targetName
        })
      });
      const data = await resp.json();
      if (data.status === "ok") {
        if (action === "create_socket" || action === "create_session" || action === "rename_session") {
          if (action === "create_socket") card.socket = targetName;
          card.session = targetName;
        } else if (action === "kill_socket") {
          card.socket = "default";
          card.session = "";
        } else if (action === "kill_session") {
          card.session = "";
        }
        await syncSocketsAndSessionsForActiveCard();
        updateCardIframe(activeCardId);
      } else {
        alert("Error: " + data.error);
      }
    } catch (err) {
      alert("Request failed: " + err);
    }
  }

  const btnCreateSocket = document.getElementById('btn-create-socket');
  if (btnCreateSocket) {
    btnCreateSocket.addEventListener('click', () => {
      const name = prompt("Enter new socket name:");
      if (name && name.trim()) performTmuxManageAction('create_socket', name.trim());
    });
  }

  const btnKillSocket = document.getElementById('btn-kill-socket');
  if (btnKillSocket) {
    btnKillSocket.addEventListener('click', () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      if (confirm(`Are you sure you want to completely kill the socket '${card.socket}' and ALL its sessions?`)) {
        performTmuxManageAction('kill_socket');
      }
    });
  }

  const btnCreateSession = document.getElementById('btn-create-session');
  if (btnCreateSession) {
    btnCreateSession.addEventListener('click', () => {
      const name = prompt("Enter new session name:");
      if (name && name.trim()) performTmuxManageAction('create_session', name.trim());
    });
  }

  const btnRenameSession = document.getElementById('btn-rename-session');
  if (btnRenameSession) {
    btnRenameSession.addEventListener('click', () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      const name = prompt(`Rename session '${card.session}' to:`, card.session);
      if (name && name.trim() && name.trim() !== card.session) {
        performTmuxManageAction('rename_session', name.trim());
      }
    });
  }

  const btnKillSession = document.getElementById('btn-kill-session');
  if (btnKillSession) {
    btnKillSession.addEventListener('click', () => {
      if (!activeCardId || !terminalCards[activeCardId]) return;
      const card = terminalCards[activeCardId];
      if (confirm(`Are you sure you want to kill the session '${card.session}'?`)) {
        performTmuxManageAction('kill_session');
      }
    });
  }
"""

# Append to DOMContentLoaded block
content = content.replace("  // --- END DOMContentLoaded ---", js_code + "\n  // --- END DOMContentLoaded ---")

with open("/home/super/Work/unix-hub/ui-web-portal/web/static/js/mobile.js", "w") as f:
    f.write(content)
