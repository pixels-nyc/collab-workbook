#!/usr/bin/env bash
# Isolated tmux-socket launcher for n8n-io/nod (Pi Durable) wired to PixOS :8400.
# Usage: scripts/pixos-nod.sh [--instance <name>] [--net bridge|host] {doctor|config|start|attach|status|stop}
# System Node is never touched: an isolated Node 24 dir is prepended to PATH when found.
# --net host shares the host stack (for nodes where WARP/nftables blocks bridge egress);
# default bridge preserves full container isolation.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NOD_DIR="${PIXOS_NOD_DIR:-$HOME/nod}"
INSTANCE="default"
NETMODE="bridge"
ARGS=()
for a in "$@"; do
  if [ "${WANT_INST:-}" = "1" ]; then
    INSTANCE="$a"; WANT_INST=""; continue
  fi
  if [ "${WANT_NET:-}" = "1" ]; then
    NETMODE="$a"; WANT_NET=""; continue
  fi
  case "$a" in
    --instance) WANT_INST="1" ;;
    --net) WANT_NET="1" ;;
    *) ARGS+=("$a") ;;
  esac
done
case "$NETMODE" in
  bridge|host|auto) ;;
  *) echo "error: --net must be bridge, host, or auto" >&2; exit 2 ;;
esac
if [ "$NETMODE" = "auto" ]; then
  # WARP-aware: hosts with CloudflareWARP get host net (bridge egress blocked);
  # plain Linux keeps full container isolation. Zero changes on tp.
  if PYTHONPATH="${REPO_ROOT}:${REPO_ROOT}/cli/src" python3 -c \
    "from compute.net_watch import detect_net_stack; s=detect_net_stack(); raise SystemExit(0 if s['has_warp'] else 1)" 2>/dev/null; then
    NETMODE="host"
  else
    NETMODE="bridge"
  fi
fi
set -- "${ARGS[@]:-doctor}"
SANITIZED="$(printf '%s' "$INSTANCE" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9_-' '-' | sed 's/^-*//;s/-*$//')"
[ -n "$SANITIZED" ] || SANITIZED="default"
SOCK="pixos-nod-${SANITIZED}"
VAULT_FILE="nod_${SANITIZED}_vault.key"
export PYTHONPATH="${REPO_ROOT}:${REPO_ROOT}/cli/src:${PYTHONPATH:-}"

# Isolated Node 24: prefer fnm, then nvm, without touching system Node.
# Falls back to ~/.local/bin (user pnpm) then system node (>= 24.21 required).
NODE24_DIR=""
for cand in \
  "$HOME/.local/share/fnm/node-versions/v24"*/installation/bin \
  "$HOME/.nvm/versions/node/v24"*/bin; do
  # shellcheck disable=SC2086
  for d in $cand; do
    if [ -x "$d/node" ]; then
      export PATH="$d:$PATH"
      NODE24_DIR="$d"
      break 2
    fi
  done
done
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) export PATH="$HOME/.local/bin:$PATH" ;;
esac
case ":$PATH:" in
  *":$HOME/.local/share/npm-global/bin:"*) ;;
  *) export PATH="$HOME/.local/share/npm-global/bin:$PATH" ;;
esac
export NODE24_DIR

CMD="${1:-doctor}"
case "$CMD" in
  doctor)
    python3 -m compute.nod_bridge doctor
    ;;
  config)
    shift || true
    python3 -m compute.nod_bridge config "$@"
    ;;
  start)
    python3 -m compute.nod_bridge doctor >/dev/null
    if [ ! -f "${NOD_DIR}/package.json" ]; then
      echo "Cloning n8n-io/nod into ${NOD_DIR}..."
      git clone https://github.com/n8n-io/nod.git "$NOD_DIR"
    fi
    VAULT_PATH="$(PIXOS_NOD_VAULT_FILE="$VAULT_FILE" python3 -m compute.nod_bridge ensure-vault)"
    if tmux -L "$SOCK" has-session -t nod 2>/dev/null; then
      echo "Nod already running in tmux socket '${SOCK}' (attach with: $0 --instance ${SANITIZED} attach)"
      exit 0
    fi
    if [ "$NETMODE" = "host" ]; then
      # WARP/nftables blocks bridge egress on this node: build over host net.
      # docker compose auto-loads compose.override.yaml; removed for bridge mode.
      cat > "${NOD_DIR}/compose.override.yaml" <<'YAML'
services:
  browser:
    build:
      network: host
  workspace:
    build:
      network: host
YAML
    else
      rm -f "${NOD_DIR}/compose.override.yaml"
    fi
    tmux -L "$SOCK" new-session -d -s nod -c "$NOD_DIR" \
      "export NOD_VAULT_KEY=\"\$(cat '${VAULT_PATH}')\"; export COREPACK_ENABLE_DOWNLOAD_PROMPT=0; export PATH=\"${NODE24_DIR}:\$PATH\"; hash -r; corepack enable && PIXOS_NOD_NET='${NETMODE}' pnpm start 2>&1 | tee -a '/tmp/pixos-nod-${SANITIZED}.log'; echo \"EXITED rc=\$?\"; exec bash"
    echo "Started Nod (Pi Durable) instance '${SANITIZED}' (net=${NETMODE}) in isolated tmux socket '${SOCK}'"
    ;;
  attach)
    exec tmux -L "$SOCK" attach -t nod
    ;;
  status)
    if tmux -L "$SOCK" has-session -t nod 2>/dev/null; then
      echo "running (tmux -L ${SOCK} -t nod)"
    else
      echo "stopped"
    fi
    ;;
  stop)
    tmux -L "$SOCK" kill-session -t nod 2>/dev/null && echo "stopped" || echo "not running"
    ;;
  *)
    echo "usage: $0 [--instance <name>] [--net auto|bridge|host] {doctor|config|start|attach|status|stop}" >&2
    exit 2
    ;;
esac
