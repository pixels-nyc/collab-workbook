#!/usr/bin/env python3
"""
webrtc_portal.py — unix-hub: Audio Management Signaling Server

Serves HTTPS + WebRTC audio bridge.
Browser peers send audio-only MediaStream → aiortc → PipeWire named sink.

Usage:
    python3 webrtc_portal.py [--host 0.0.0.0] [--port 8090]

TLS:
    Cert: ~/.config/unix-hub/tls/cert.pem
    Key:  ~/.config/unix-hub/tls/key.pem
    First visit: accept the self-signed cert in the browser.

Environment:
    PULSE_SERVER   — PipeWire socket (default: unix:/run/user/1000/pulse/native)
    DISPLAY        — X display (default: :20)
"""

import asyncio
import base64
from datetime import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

# ── aiortc / aiohttp ─────────────────────────────────────────────────────────
from aiohttp import web, WSMsgType
from aiortc import RTCPeerConnection, RTCSessionDescription, MediaStreamTrack
from aiortc.contrib.media import MediaBlackhole
import fractions

# Add backend-coordinator to path to access TmuxWorkspaceBridge
import sys
_portal_root = Path(__file__).resolve().parent
_audio_root = _portal_root.parent.parent / "runtime" / "audio"
for _p in (
    str(_audio_root / "backend-coordinator"),
    str(_audio_root / "bin"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend-coordinator"),
):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.append(_p)
import tmux_workspace_bridge

# ── Config ────────────────────────────────────────────────────────────────────
PULSE_SERVER  = os.environ.get("PULSE_SERVER",
    f"unix:/run/user/{os.getuid()}/pulse/native")
DISPLAY       = os.environ.get("DISPLAY", ":20")
BASE_SINKS    = ["voice_sink", "memo_sink",
                  "media_sink", "obs_sink", "gui_sink"]
SAMPLE_RATE   = 48000
CHANNELS      = 1
HOST          = "0.0.0.0"
PORT          = 8090
TLS_CERT      = Path.home() / ".config/pixos/tls/cert.pem"
TLS_KEY       = Path.home() / ".config/pixos/tls/key.pem"
TLS_CERT_LEGACY = Path.home() / ".config/unix-hub/tls/cert.pem"
TLS_KEY_LEGACY  = Path.home() / ".config/unix-hub/tls/key.pem"
import json
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
try:
    import pixos_audio_config as pixcfg
    COORDINATOR_URL = os.environ.get("COORDINATOR_URL") or \
        pixcfg.load_node().get("coordinator")
except Exception:
    pixcfg = None
    COORDINATOR_URL = os.environ.get("COORDINATOR_URL")
if not COORDINATOR_URL:
    for _cfg_path in (Path.home() / ".config/pixos/audio-node.json",
                      Path.home() / ".config/audio-patchbay/config.json",
                      Path.home() / ".config/unix-hub/config.json"):
        try:
            if _cfg_path.exists():
                with open(_cfg_path, "r") as f:
                    _cfg = json.load(f)
                    COORDINATOR_URL = _cfg.get("coordinator")
                    if COORDINATOR_URL:
                        break
        except Exception:
            continue
if not COORDINATOR_URL:
    COORDINATOR_URL = "http://127.0.0.1:8095"

PATCHBAY_SECRET = os.environ.get("PATCHBAY_SECRET", "")

# Cache remote node status to prevent hanging UI requests
NODE_STATUS_CACHE = {}

PORTAL_DIR    = Path(__file__).resolve().parent
_audio_dir    = PORTAL_DIR.parent.parent / "runtime" / "audio"
BASE_DIR      = _audio_dir if _audio_dir.exists() else PORTAL_DIR.parent
TEMPLATES_DIR = (PORTAL_DIR / "web" / "templates") if (PORTAL_DIR / "web" / "templates").exists() else (BASE_DIR / "ui-web-portal" / "web" / "templates")

_TAILNET_SHIM = """<script>(function(){
  var m = window.location.pathname.match(/^(\\/tailnet\\/(?:[^/]+\\/)?(?:audio|unix-hub|8090|decentralized|7690))(?:\\/|$)/);
  if (!m) return;
  var base = m[1];
  window.__PIXOS_BASE__ = base;
  var _f = window.fetch;
  window.fetch = function(u, opts){
    if (typeof u === "string" && u.charAt(0) === "/" && u.indexOf("//") !== 0 && u.indexOf(base + "/") !== 0) {
      u = base + u;
    }
    return _f.call(window, u, opts);
  };
  var _WS = window.WebSocket;
  if (_WS) {
    window.WebSocket = function(url, protocols){
      try {
        if (typeof url === "string") {
          var parsed = new URL(url, window.location.href);
          if (parsed.host === window.location.host && parsed.pathname.charAt(0) === "/" && parsed.pathname.indexOf(base + "/") !== 0) {
            parsed.pathname = base + parsed.pathname;
            url = parsed.toString();
          }
        }
      } catch (e) {}
      return protocols !== undefined ? new _WS(url, protocols) : new _WS(url);
    };
    window.WebSocket.prototype = _WS.prototype;
    window.WebSocket.CONNECTING = _WS.CONNECTING;
    window.WebSocket.OPEN = _WS.OPEN;
    window.WebSocket.CLOSING = _WS.CLOSING;
    window.WebSocket.CLOSED = _WS.CLOSED;
  }
})();</script>"""

def load_template(filename: str) -> str:
    path = TEMPLATES_DIR / filename
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
            
        import re
        def repl(m):
            inc_file = m.group(1).strip()
            return load_template(inc_file)
            
        rendered = re.sub(r'<!--\s*INCLUDE:\s*(.+?)\s*-->', repl, content)
        if "<head>" in rendered and "window.__PIXOS_BASE__ =" not in rendered:
            rendered = rendered.replace("<head>", "<head>\n" + _TAILNET_SHIM, 1)
        return rendered
    except Exception as e:
        log.error(f"Failed to read template {filename} from {path}: {e}")
        return f"<h1>Error loading template {filename}</h1>"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [signal] %(levelname)s: %(message)s",
)
log = logging.getLogger("webrtc-portal")

# ── Active peer connections ───────────────────────────────────────────────────
# { peer_id: { "pc": RTCPeerConnection, "sink": str, "proc": subprocess } }
_peers: dict[str, dict] = {}


# ── PipeWire sink management ─────────────────────────────────────────────────

def pactl(*args) -> str:
    env = {**os.environ, "PULSE_SERVER": PULSE_SERVER}
    r = subprocess.run(["pactl"] + list(args),
                       capture_output=True, text=True, env=env)
    return r.stdout.strip()


def sink_exists(name: str) -> bool:
    return name in pactl("list", "short", "sinks")


def create_sink(name: str) -> bool:
    if sink_exists(name):
        return True
    result = subprocess.run(
        ["pactl", "load-module", "module-null-sink",
         f"sink_name={name}",
         f"sink_properties=device.description=unix-hub-{name}"],
        capture_output=True,
        env={**os.environ, "PULSE_SERVER": PULSE_SERVER},
    )
    ok = result.returncode == 0
    if ok:
        log.info(f"Created sink: {name}")
    else:
        log.error(f"Failed to create sink {name}: {result.stderr.decode()}")
    return ok


def destroy_sink(name: str):
    if not sink_exists(name):
        return
    # Find the module ID for this sink
    lines = pactl("list", "short", "modules").splitlines()
    for line in lines:
        if f"sink_name={name}" in line:
            parts = line.split()
            if parts:
                subprocess.run(
                    ["pactl", "unload-module", parts[0]],
                    env={**os.environ, "PULSE_SERVER": PULSE_SERVER},
                    capture_output=True,
                )
                log.info(f"Destroyed sink: {name}")
                return


def ensure_base_sinks():
    for sink in BASE_SINKS:
        create_sink(sink)
    _ensure_virtual_mic()


def _ensure_virtual_mic():
    """Create module-virtual-source so browsers see bridge_mic as a real microphone."""
    env = {**os.environ, "PULSE_SERVER": PULSE_SERVER}
    
    # Always unload existing virtual source module if it exists to avoid orphaned links
    try:
        modules_output = subprocess.run(
            ["pactl", "list", "short", "modules"],
            capture_output=True, text=True, env=env
        ).stdout
        for line in modules_output.splitlines():
            if "module-virtual-source" in line and "source_name=bridge_mic" in line:
                parts = line.split()
                if parts:
                    log.info(f"Unloading existing virtual source module: {parts[0]}")
                    subprocess.run(["pactl", "unload-module", parts[0]], env=env, capture_output=True)
                    break
    except Exception as e:
        log.warning(f"Failed to check/unload existing virtual source module: {e}")

    r = subprocess.run(
        ["pactl", "load-module", "module-virtual-source",
         "source_name=bridge_mic",
         "source_properties=device.description=unix-hub Virtual Mic",
         "master=voice_sink.monitor"],
        capture_output=True, env=env,
    )
    if r.returncode == 0:
        log.info("Virtual mic created: bridge_mic → voice_sink.monitor")
        subprocess.run(["pactl", "set-default-source", "output.bridge_mic"], env=env)
        # Explicitly link the ports to ensure audio flow in headless/crd sessions
        import time
        for i in range(10):  # wait up to 5 seconds for ports to appear
            # Attempt mono link first
            res = subprocess.run(["pw-link", "voice_sink:monitor_MONO", "input.bridge_mic:input_FL"], capture_output=True, env=env)
            if res.returncode == 0:
                subprocess.run(["pw-link", "voice_sink:monitor_MONO", "input.bridge_mic:input_FR"], capture_output=True, env=env)
                log.info("Successfully linked voice_sink.monitor (MONO) to bridge_mic")
                break
            # Fall back to stereo FL/FR
            res = subprocess.run(["pw-link", "voice_sink:monitor_FL", "input.bridge_mic:input_FL"], capture_output=True, env=env)
            if res.returncode == 0:
                subprocess.run(["pw-link", "voice_sink:monitor_FR", "input.bridge_mic:input_FR"], capture_output=True, env=env)
                log.info("Successfully linked voice_sink.monitor (stereo) to bridge_mic")
                break
            time.sleep(0.5)
    else:
        log.warning(f"Virtual mic creation failed: {r.stderr.decode().strip()}")



def list_sinks() -> list[str]:
    lines = pactl("list", "short", "sinks").splitlines()
    return [line.split()[1] for line in lines if len(line.split()) >= 2]


# ── Audio track → pacat pipe ─────────────────────────────────────────────────

class AudioSinkWriter:
    """
    Receives audio frames from an aiortc AudioStreamTrack and
    writes PCM float32 to a pacat process targeting a named sink.
    """

    def __init__(self, peer_id: str, sink_name: str, track: MediaStreamTrack, latency_ms: int | str | None = None):
        self.peer_id   = peer_id
        self.sink_name = sink_name
        self.track     = track
        self.latency_ms = latency_ms
        self._proc     = None
        self._task     = None

    def start(self):
        env = {**os.environ, "PULSE_SERVER": PULSE_SERVER}
        playback_latency = str(self.latency_ms) if self.latency_ms is not None else os.environ.get("HIER_AUDIO_PLAYBACK_LATENCY_MS", "50")
        self._proc = subprocess.Popen(
            ["pacat", "--playback",
             f"--device={self.sink_name}",
             "--format=float32le",
             f"--rate={SAMPLE_RATE}",
             "--channels=1",
             f"--latency-msec={playback_latency}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        log.info(f"[{self.peer_id}] pacat started → {self.sink_name}")
        self._task = asyncio.ensure_future(self._consume())

    async def _consume(self):
        import av
        import numpy as np
        log.info(f"[{self.peer_id}] Starting audio consumer loop for track {self.track}")
        try:
            resampler = av.AudioResampler(
                format="fltp",
                layout="mono",
                rate=SAMPLE_RATE,
            )
            frame_count = 0
            while True:
                try:
                    frame = await self.track.recv()
                except Exception as e:
                    log.error(f"[{self.peer_id}] track.recv() error: {e}")
                    break

                frame_count += 1
                if frame_count <= 5 or frame_count % 100 == 0:
                    # Compute incoming frame properties
                    incoming_pcm = frame.to_ndarray()
                    pcm_float = incoming_pcm.astype(np.float32) / 32768.0 if incoming_pcm.dtype == np.int16 else incoming_pcm.astype(np.float32)
                    incoming_rms = np.sqrt(np.mean(pcm_float ** 2)) if pcm_float.size > 0 else 0.0
                    log.info(
                        f"[{self.peer_id}] Frame {frame_count}: "
                        f"rate={frame.sample_rate}, samples={frame.samples}, "
                        f"format={frame.format.name}, layout={frame.layout.name}, "
                        f"incoming_rms={incoming_rms:.6f}"
                    )

                # Resample to target format
                resampled = resampler.resample(frame)
                for rf in resampled:
                    # av fltp: planar float, shape (channels, samples)
                    pcm = rf.to_ndarray()  # shape: (1, N) float32
                    if frame_count <= 5 or frame_count % 100 == 0:
                        resampled_rms = np.sqrt(np.mean(pcm[0] ** 2)) if pcm.size > 0 else 0.0
                        log.info(f"[{self.peer_id}] Resampled frame: rate={rf.sample_rate}, samples={rf.samples}, rms={resampled_rms:.6f}")
                    
                    raw = pcm[0].astype("float32").tobytes()
                    if self._proc and self._proc.stdin:
                        try:
                            self._proc.stdin.write(raw)
                        except BrokenPipeError:
                            log.warning(f"[{self.peer_id}] pacat process stdin broken pipe")
                            break
        except Exception as e:
            log.error(f"[{self.peer_id}] Audio consume error: {e}", exc_info=True)
        finally:
            self.stop()

    def stop(self):
        if self._proc:
            try:
                self._proc.stdin.close()
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
        log.info(f"[{self.peer_id}] Audio writer stopped")


class PipeWireSourceTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, sink_name: str):
        super().__init__()
        self.sink_name = sink_name
        self._proc = None
        self._timestamp = 0
        self._started = False

    def start(self):
        env = {**os.environ, "PULSE_SERVER": PULSE_SERVER}
        record_latency = os.environ.get("HIER_AUDIO_RECORD_LATENCY_MS", "20")
        # Record from monitor of the sink
        self._proc = subprocess.Popen(
            ["pacat", "--record",
             f"--device={self.sink_name}.monitor",
             "--format=s16le",
             "--rate=48000",
             "--channels=1",
             f"--latency-msec={record_latency}"],
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        self._started = True
        log.info(f"Started PipeWireSourceTrack recording from {self.sink_name}.monitor")

    async def recv(self) -> av.AudioFrame:
        if not self._started:
            self.start()

        # We want to yield 20ms frames of 48kHz mono s16.
        # 20ms at 48000Hz = 960 samples.
        # Mono s16 = 2 bytes per sample. So 960 * 2 = 1920 bytes.
        sample_rate = 48000
        samples_per_frame = 960
        bytes_to_read = samples_per_frame * 2
        
        loop = asyncio.get_running_loop()
        try:
            raw = await loop.run_in_executor(
                None, self._proc.stdout.read, bytes_to_read
            )
            if not raw or len(raw) < bytes_to_read:
                # yield silence on EOF or short read
                raw = b"\x00" * bytes_to_read
                await asyncio.sleep(0.02)
        except Exception as e:
            log.error(f"PipeWireSourceTrack read error: {e}")
            raw = b"\x00" * bytes_to_read
            await asyncio.sleep(0.02)

        import numpy as np
        data = np.frombuffer(raw, dtype=np.int16).reshape(1, -1)
        
        frame = av.AudioFrame.from_ndarray(data, format="s16", layout="mono")
        frame.sample_rate = sample_rate
        frame.time_base = fractions.Fraction(1, sample_rate)
        frame.pts = self._timestamp
        self._timestamp += samples_per_frame
        
        return frame

    def stop(self):
        if self._proc:
            try: self._proc.terminate()
            except Exception: pass
            self._proc = None
        self._started = False


# ── WebRTC offer/answer ───────────────────────────────────────────────────────

async def handle_offer(request: web.Request) -> web.Response:
    data = await request.json()

    peer_id  = data.get("peer_id") or str(uuid.uuid4())[:8]
    sdp      = data.get("sdp")
    sdp_type = data.get("type", "offer")
    sink_req = data.get("sink", "voice_sink")   # preferred sink
    latency_req = data.get("latency") or data.get("latency_ms") # custom latency setting

    if not sdp:
        return web.json_response({"error": "missing sdp"}, status=400)

    # Validate / create the requested sink
    if sink_req not in BASE_SINKS:
        # Check if the sink is already in use by another active peer
        in_use_sinks = {p["sink"] for p in _peers.values()}
        if sink_req in in_use_sinks:
            base_name = sink_req
            counter = 2
            while f"{base_name}_{counter}" in in_use_sinks:
                counter += 1
            sink_req = f"{base_name}_{counter}"
            log.info(f"[{peer_id}] Sink name collision! Auto-uniquified to: {sink_req}")
        
        # Create virtual sink if it doesn't exist
        if not sink_exists(sink_req):
            if sink_req.startswith("voice_") or sink_req.startswith("memo_") or sink_req.startswith("media_") or sink_req.startswith("obs_"):
                create_sink(sink_req)
            else:
                sink_req = "voice_sink"

    log.info(f"[{peer_id}] Offer received → routing to {sink_req}")

    pc = RTCPeerConnection()
    writer: AudioSinkWriter | None = None

    # Always add gui_sink source track so browser can play graphical app audio
    source_track = PipeWireSourceTrack("gui_sink")
    pc.addTrack(source_track)

    @pc.on("track")
    def on_track(track):
        nonlocal writer
        if track.kind == "audio":
            log.info(f"[{peer_id}] Audio track received: {track.kind}")
            writer = AudioSinkWriter(peer_id, sink_req, track, latency_ms=latency_req)
            writer.start()
        else:
            # Ignore video — audio only
            log.debug(f"[{peer_id}] Ignoring {track.kind} track")
            blackhole = MediaBlackhole()
            blackhole.addTrack(track)
            asyncio.ensure_future(blackhole.start())

    @pc.on("datachannel")
    def on_datachannel(channel):
        log.info(f"[{peer_id}] Data channel opened: {channel.label}")
        @channel.on("message")
        def on_message(message):
            try:
                import json
                msg_data = json.loads(message)
                if msg_data.get("event") == "speaking":
                    speaking = msg_data.get("speaking", False)
                    # Broadcast to all connected portal clients
                    asyncio.ensure_future(broadcast_to_portal_clients({
                        "event": "peer_speaking",
                        "peer_id": peer_id,
                        "sink": sink_req,
                        "speaking": speaking
                    }))
            except Exception as e:
                log.error(f"[{peer_id}] Error handling datachannel message: {e}")

    @pc.on("connectionstatechange")
    async def on_state():
        state = pc.connectionState
        log.info(f"[{peer_id}] Connection state: {state}")
        if state == "disconnected":
            # Delayed cleanup task for 15s grace period to handle transient drops
            async def delayed_cleanup():
                await asyncio.sleep(15)
                if peer_id in _peers and _peers[peer_id]["pc"] == pc:
                    current_state = pc.connectionState
                    if current_state in ("disconnected", "failed", "closed"):
                        log.info(f"[{peer_id}] Grace period expired. Cleaning up peer.")
                        await _cleanup_peer(peer_id)
            asyncio.create_task(delayed_cleanup())
        elif state in ("failed", "closed"):
            await _cleanup_peer(peer_id)

    # Load external network mode configuration
    def load_network_data_mode():
        cfg_path = Path.home() / ".config/network-data-mode.json"
        metered_path = Path.home() / ".config/wifi-metered-profiles.json"
        is_lte = False
        bitrate = 64000
        force_mono = False
        enable_dtx = False
        try:
            cfg = {}
            if cfg_path.exists():
                with open(cfg_path, "r") as f:
                    cfg = json.load(f)
            mode = cfg.get("mode", "auto")
            webrtc_cfg = cfg.get("webrtc", {})
            
            if mode == "lte":
                is_lte = True
            elif mode == "auto":
                if metered_path.exists():
                    with open(metered_path, "r") as f:
                        metered_data = json.load(f)
                        if any(metered_data.values()):
                            is_lte = True

            if is_lte:
                bitrate = webrtc_cfg.get("lte_bitrate_bps", 16000)
                force_mono = webrtc_cfg.get("force_mono", True)
                enable_dtx = webrtc_cfg.get("enable_dtx", True)
            else:
                bitrate = webrtc_cfg.get("hq_bitrate_bps", 64000)
        except Exception as e:
            log.warning(f"Error loading network data mode config: {e}")
        return is_lte, bitrate, force_mono, enable_dtx

    is_lte_active, target_bitrate, force_mono, enable_dtx = load_network_data_mode()
    log.info(f"[{peer_id}] WebRTC Network Profile: LTE={is_lte_active}, Bitrate={target_bitrate}bps, DTX={enable_dtx}, Mono={force_mono}")

    await pc.setRemoteDescription(
        RTCSessionDescription(sdp=sdp, type=sdp_type)
    )
    answer = await pc.createAnswer()

    # Munge Opus SDP parameters dynamically based on external configuration
    if answer and answer.sdp:
        lines = answer.sdp.splitlines()
        new_lines = []
        for line in lines:
            if line.startswith("a=fmtp:111"):
                # Opus format parameters
                params = [line]
                if is_lte_active:
                    params.append(f";maxaveragebitrate={target_bitrate}")
                    if enable_dtx:
                        params.append(";usedtx=1")
                    if force_mono:
                        params.append(";stereo=0;sprop-stereo=0")
                line = "".join(params)
            new_lines.append(line)
        answer = RTCSessionDescription(sdp="\r\n".join(new_lines) + "\r\n", type=answer.type)

    await pc.setLocalDescription(answer)

    _peers[peer_id] = {
        "pc":     pc,
        "sink":   sink_req,
        "writer": writer,
        "source_track": source_track,
    }

    return web.json_response({
        "peer_id": peer_id,
        "type":    pc.localDescription.type,
        "sdp":     pc.localDescription.sdp,
        "sink":    sink_req,
    })


async def _cleanup_peer(peer_id: str):
    peer = _peers.pop(peer_id, None)
    if not peer:
        return
    if peer.get("writer"):
        peer["writer"].stop()
    if peer.get("source_track"):
        peer["source_track"].stop()
    try:
        await peer["pc"].close()
    except Exception:
        pass
    # Destroy dynamic sinks (not the base 5)
    sink = peer.get("sink", "")
    if sink and sink not in BASE_SINKS and sink_exists(sink):
        destroy_sink(sink)
    log.info(f"[{peer_id}] Cleaned up")


# ── REST API ──────────────────────────────────────────────────────────────────

async def handle_list_sinks(request: web.Request) -> web.Response:
    sinks = list_sinks()
    peers = [
        {"peer_id": pid, "sink": p["sink"]}
        for pid, p in _peers.items()
    ]
    return web.json_response({"sinks": sinks, "peers": peers})


async def handle_ice(request: web.Request) -> web.Response:
    """Receive ICE candidates from browser after initial offer."""
    data = await request.json()
    peer_id   = data.get("peer_id")
    candidate = data.get("candidate")

    peer = _peers.get(peer_id)
    if not peer or not candidate:
        return web.json_response({"error": "unknown peer"}, status=404)

    from aiortc import RTCIceCandidate
    from aiortc.sdp import candidate_from_sdp

    try:
        ice = candidate_from_sdp(candidate["candidate"].split(":", 1)[1])
        ice.sdpMid          = candidate.get("sdpMid")
        ice.sdpMLineIndex   = candidate.get("sdpMLineIndex")
        await peer["pc"].addIceCandidate(ice)
    except Exception as e:
        log.warning(f"[{peer_id}] ICE candidate error: {e}")

    return web.json_response({"ok": True})


async def handle_disconnect(request: web.Request) -> web.Response:
    peer_id = request.match_info.get("peer_id")
    await _cleanup_peer(peer_id)
    return web.json_response({"ok": True})


async def handle_create_sink(request: web.Request) -> web.Response:
    data = await request.json()
    name = data.get("name", "").strip()
    if not name or not any(name.startswith(p) for p in ("voice_", "memo_", "media_", "obs_")):
        return web.json_response({"error": "name must be a known sink (voice_sink, memo_sink, media_sink, obs_sink)"}, status=400)
    ok = create_sink(name)
    return web.json_response({"ok": ok, "name": name})


async def handle_list_profiles_proxy(request: web.Request) -> web.Response:
    """Proxy GET /api/profiles to coordinator."""
    import aiohttp
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/profiles", timeout=2.0) as resp:
                data = await resp.json()
                return web.json_response(data)
    except Exception as e:
        log.error(f"Failed to fetch profiles from coordinator: {e}")
        return web.json_response({"error": str(e)}, status=500)


async def handle_apply_profile_proxy(request: web.Request) -> web.Response:
    """Proxy POST /api/profiles/{profile_id}/apply to coordinator."""
    profile_id = request.match_info.get("profile_id")
    import aiohttp
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{COORDINATOR_URL}/api/profiles/{profile_id}/apply", timeout=2.0) as resp:
                data = await resp.json()
                return web.json_response(data, status=resp.status)
    except Exception as e:
        log.error(f"Failed to apply profile {profile_id}: {e}")
        return web.json_response({"error": str(e)}, status=500)


async def handle_clear_profile_proxy(request: web.Request) -> web.Response:
    """Proxy POST /api/profiles/clear to coordinator."""
    import aiohttp
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{COORDINATOR_URL}/api/profiles/clear", timeout=2.0) as resp:
                data = await resp.json()
                return web.json_response(data, status=resp.status)
    except Exception as e:
        log.error(f"Failed to clear profile: {e}")
        return web.json_response({"error": str(e)}, status=500)


# ── Browser portal page ───────────────────────────────────────────────────────

# PORTAL_HTML removed (moved to templates/portal.html)


def get_target_files(socket_name: str) -> tuple[Path, Path]:
    base_dir = Path.home() / ".config/unix-hub/voice"
    if not socket_name or socket_name == "default":
        return base_dir / "target_session", base_dir / "target_pane"
    else:
        safe_socket = "".join(c for c in socket_name if c.isalnum() or c in ("-", "_"))
        return base_dir / f"target_session_{safe_socket}", base_dir / f"target_pane_{safe_socket}"


async def run_tmux_cmd(node_id: str, socket_name: str, tmux_args: list[str]) -> str:
    is_remote = False
    node_ip = None
    key_auth = True
    
    DEFAULT_NODES = {
        "bl": {"ip": "100.123.153.75", "key_auth": True},
        "zb": {"ip": "100.93.224.14", "key_auth": True},
        "tp": {"ip": "100.64.120.18", "key_auth": False},
        "inspiron": {"ip": "100.99.226.97", "key_auth": True}
    }
    
    import socket
    if node_id and node_id != "local" and node_id != socket.gethostname():
        is_remote = True
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                    if resp.status == 200:
                        state = await resp.json()
                        nodes = state.get("nodes", {})
                        if node_id in nodes:
                            node_ip = nodes[node_id].get("ip")
        except Exception:
            pass
            
        if not node_ip and node_id in DEFAULT_NODES:
            node_ip = DEFAULT_NODES[node_id]["ip"]
            
        if node_id in DEFAULT_NODES:
            key_auth = DEFAULT_NODES[node_id].get("key_auth", False)

    if is_remote and node_ip:
        import time
        cache_entry = NODE_STATUS_CACHE.get(node_id)
        if cache_entry:
            is_online, last_checked = cache_entry
            now = time.time()
            ttl = 60.0 if is_online else 15.0
            if now - last_checked < ttl:
                if not is_online:
                    raise Exception(f"Node {node_id} is cached as offline")

    cmd_args = ["tmux"]
    if socket_name:
        cmd_args.extend(["-L", socket_name])
    cmd_args.extend(tmux_args)
    
    if is_remote and node_ip:
        ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=3"]
        import shlex
        if not key_auth:
            ssh_opts += ["-o", "PubkeyAuthentication=no"]
            cmd = ["sshpass", "-p", "2222", "ssh"] + ssh_opts + [f"super@{node_ip}", shlex.join(cmd_args)]
        else:
            cmd = ["ssh"] + ssh_opts + [f"super@{node_ip}", shlex.join(cmd_args)]
    else:
        cmd = cmd_args
        
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout)
        output = stdout.decode()
        if is_remote and node_ip:
            import time
            NODE_STATUS_CACHE[node_id] = (True, time.time())
        return output
    except Exception as e:
        if is_remote and node_ip:
            import time
            NODE_STATUS_CACHE[node_id] = (False, time.time())
        raise e


def resolve_workspace_from_path(path: str) -> str:
    if not path:
        return "default"
    try:
        from pathlib import Path
        p = Path(path)
        if p.name:
            return p.name
    except Exception:
        pass
    return "default"


async def handle_list_sockets(request: web.Request) -> web.Response:
    node_id = request.query.get("node", "")
    is_remote = False
    node_ip = None
    key_auth = True
    
    DEFAULT_NODES = {
        "bl": {"ip": "100.123.153.75", "key_auth": True},
        "zb": {"ip": "100.93.224.14", "key_auth": True},
        "tp": {"ip": "100.64.120.18", "key_auth": False},
        "inspiron": {"ip": "100.99.226.97", "key_auth": True}
    }
    
    import socket
    target_node = node_id if node_id else "local"
    node_keys = [target_node]
    if target_node == "local":
        node_keys.append(socket.gethostname())

    # Try coordinator state first to avoid slow blocking calls
    coordinator_state = None
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    coordinator_state = await resp.json()
    except Exception as e:
        log.warning(f"Failed to query coordinator state in handle_list_sockets: {e}")

    if coordinator_state:
        nodes_info = coordinator_state.get("nodes", {})
        for n_key in node_keys:
            if n_key in nodes_info:
                sockets = ["default"]
                terminals = nodes_info[n_key].get("terminals", [])
                for term in terminals:
                    sock = term.get("socket", "default")
                    if sock not in sockets:
                        sockets.append(sock)
                return web.json_response({"sockets": sorted(sockets)})

    # Fallback to SSH / local scan if node not in coordinator state
    if node_id and node_id != "local" and node_id != socket.gethostname():
        is_remote = True
        if coordinator_state:
            nodes = coordinator_state.get("nodes", {})
            if node_id in nodes:
                node_ip = nodes[node_id].get("ip")
            
        if not node_ip and node_id in DEFAULT_NODES:
            node_ip = DEFAULT_NODES[node_id]["ip"]
            
        if node_id in DEFAULT_NODES:
            key_auth = DEFAULT_NODES[node_id].get("key_auth", False)

    if is_remote and node_ip:
        import time
        cache_entry = NODE_STATUS_CACHE.get(node_id)
        if cache_entry:
            is_online, last_checked = cache_entry
            now = time.time()
            ttl = 60.0 if is_online else 15.0
            if now - last_checked < ttl:
                if not is_online:
                    return web.json_response({"sockets": ["default"], "error": f"Node {node_id} is cached as offline"})

        ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=3"]
        cmd_str = "find /tmp/tmux-$(id -u) -type s 2>/dev/null"
        if not key_auth:
            ssh_opts += ["-o", "PubkeyAuthentication=no"]
            cmd = ["sshpass", "-p", "2222", "ssh"] + ssh_opts + [f"super@{node_ip}", cmd_str]
        else:
            cmd = ["ssh"] + ssh_opts + [f"super@{node_ip}", cmd_str]
        
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout)
            output = stdout.decode()
            import time
            NODE_STATUS_CACHE[node_id] = (True, time.time())
            
            sockets = ["default"]
            for line in output.splitlines():
                line = line.strip()
                if line:
                    name = Path(line).name
                    if name not in sockets:
                        sockets.append(name)
            return web.json_response({"sockets": sorted(sockets)})
        except Exception as e:
            import time
            NODE_STATUS_CACHE[node_id] = (False, time.time())
            return web.json_response({"sockets": ["default"], "error": str(e)})
    else:
        try:
            import os
            from pathlib import Path
            uid = os.getuid()
            socket_dir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{uid}"
            sockets = ["default"]
            if socket_dir.is_dir():
                for item in socket_dir.iterdir():
                    if item.is_socket():
                        name = item.name
                        if name not in sockets:
                            sockets.append(name)
            return web.json_response({"sockets": sorted(sockets)})
        except Exception as e:
            return web.json_response({"sockets": ["default"], "error": str(e)})


async def handle_list_nodes(request: web.Request) -> web.Response:
    nodes = [{"node_id": "local", "name": "Local Node (Localhost)"}]
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    state = await resp.json()
                    coordinator_nodes = state.get("nodes", {})
                    for nid, info in coordinator_nodes.items():
                        nodes.append({
                            "node_id": nid,
                            "name": info.get("name", nid),
                            "ip": info.get("ip")
                        })
    except Exception:
        pass
    
    seen = set()
    unique_nodes = []
    for n in nodes:
        if n["node_id"] not in seen:
            seen.add(n["node_id"])
            unique_nodes.append(n)
            
    return web.json_response({"nodes": unique_nodes})


async def handle_list_sessions(request: web.Request) -> web.Response:
    socket_name = request.query.get("socket", "")
    node_id = request.query.get("node", "")
    sock_filter = socket_name if socket_name else "default"
    target_node = node_id if node_id else "local"
    import aiohttp
    coordinator_state = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    coordinator_state = await resp.json()
    except Exception:
        pass

    if coordinator_state:
        nodes = coordinator_state.get("nodes", {})
        if target_node in nodes:
            node_info = nodes[target_node]
            terminals = node_info.get("terminals", [])
            
            sessions_out = []
            workspaces = {}
            for term in terminals:
                if sock_filter and term.get("socket") != sock_filter:
                    continue
                s_name = term.get("session_name")
                sessions_out.append({
                    "name": s_name,
                    "socket": term.get("socket")
                })
                workspaces[s_name] = "default"  # Simplified workspaces parsing for now
            return web.json_response({
                "sessions": sessions_out,
                "workspaces": workspaces,
                "profiles": ["default"]
            })

    python_script = f"""
import os, json, glob, subprocess

socket_name = "{socket_name}"
sock_filter = "{sock_filter}"

# 1. Scan tmux sessions
sessions = []
cmd = ["tmux"]
if socket_name:
    cmd.extend(["-L", socket_name])
cmd.extend(["list-sessions", "-F", "#S___#{{session_path}}"])

try:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        lines = proc.stdout.splitlines()
    else:
        cmd = ["tmux"]
        if socket_name:
            cmd.extend(["-L", socket_name])
        cmd.extend(["list-sessions", "-F", "#S"])
        proc2 = subprocess.run(cmd, capture_output=True, text=True)
        lines = proc2.stdout.splitlines() if proc2.returncode == 0 else []
except Exception:
    lines = []

# 2. Get profiles and map sessions
profiles = ["default"]
workspaces = {{}}
profile_dir = os.path.expanduser("~/.config/tmux/profiles")
if os.path.exists(profile_dir):
    for f in glob.glob(os.path.join(profile_dir, "*.json")):
        if os.path.basename(f).startswith("."):
            continue
        pname = os.path.splitext(os.path.basename(f))[0]
        if pname not in profiles:
            profiles.append(pname)
        try:
            with open(f, "r") as fh:
                data = json.load(fh)
            if "sessions" in data:
                for sname in data["sessions"].keys():
                    workspaces[sname] = pname
            else:
                workspaces[pname] = pname
        except Exception:
            pass

sessions_out = []
for line in lines:
    line = line.strip()
    if not line:
        continue
    parts = line.split("___", 1)
    s_name = parts[0]
    path = parts[1] if len(parts) > 1 else ""
    sessions_out.append({{
        "name": s_name,
        "socket": sock_filter
    }})
    if s_name not in workspaces:
        if path:
            workspaces[s_name] = os.path.basename(path.rstrip("/"))
        else:
            workspaces[s_name] = "default"

print(json.dumps({{"sessions": sessions_out, "workspaces": workspaces, "profiles": sorted(profiles)}}))
"""

    code, stdout, stderr = await run_node_cmd(target_node, ["python3"], stdin_data=python_script)
    if code == 0:
        try:
            res = json.loads(stdout)
            return web.json_response(res)
        except Exception as e:
            log.warning(f"Failed to parse list sessions stdout: {e}")
            
    # Fallback to empty sessions list
    return web.json_response({
        "sessions": [],
        "workspaces": {},
        "profiles": ["default"]
    })


async def handle_get_target(request: web.Request) -> web.Response:
    try:
        session_file = Path.home() / ".config/unix-hub/voice/target_session"
        pane_file = Path.home() / ".config/unix-hub/voice/target_pane"
        socket_file = Path.home() / ".config/unix-hub/voice/target_socket"
        node_file = Path.home() / ".config/unix-hub/voice/target_node"
        
        session = ""
        if session_file.exists():
            session = session_file.read_text().strip()
            
        pane = ""
        if pane_file.exists():
            pane = pane_file.read_text().strip()
            
        socket_name = ""
        if socket_file.exists():
            socket_name = socket_file.read_text().strip()
            
        node = ""
        if node_file.exists():
            node = node_file.read_text().strip()
            
        return web.json_response({"session": session, "pane": pane, "socket": socket_name, "node": node})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


def write_voice_targets(node: str, socket: str, session: str, pane: str):
    try:
        session_file = Path.home() / ".config/unix-hub/voice/target_session"
        pane_file = Path.home() / ".config/unix-hub/voice/target_pane"
        socket_file = Path.home() / ".config/unix-hub/voice/target_socket"
        node_file = Path.home() / ".config/unix-hub/voice/target_node"
        
        session_file.parent.mkdir(parents=True, exist_ok=True)
        
        if session: session_file.write_text(session)
        else:
            try: session_file.unlink()
            except FileNotFoundError: pass
            
        if pane: pane_file.write_text(pane)
        else:
            try: pane_file.unlink()
            except FileNotFoundError: pass
            
        if socket: socket_file.write_text(socket)
        else:
            try: socket_file.unlink()
            except FileNotFoundError: pass
            
        if node: node_file.write_text(node)
        else:
            try: node_file.unlink()
            except FileNotFoundError: pass
    except Exception as e:
        log.warning(f"Error in write_voice_targets: {e}")


async def handle_tmux_manage(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        action = data.get("action")
        node = data.get("node")
        socket = data.get("socket", "default")
        session = data.get("session", "")
        target_name = data.get("target_name", "")
        
        socket_arg = "" if socket == "default" else f"-L {socket}"
        
        # Build the command based on action
        cmd = ""
        if action == "create_socket":
            # Start a new tmux server with the specified socket name and create an initial session named after it
            cmd = f"tmux -L {target_name} new-session -d -s {target_name}"
        elif action == "kill_socket":
            cmd = f"tmux {socket_arg} kill-server"
        elif action == "create_session":
            cmd = f"tmux {socket_arg} new-session -d -s {target_name}"
        elif action == "rename_session":
            cmd = f"tmux {socket_arg} rename-session -t {session} {target_name}"
        elif action == "kill_session":
            cmd = f"tmux {socket_arg} kill-session -t {session}"
        else:
            return web.json_response({"error": f"Unknown action: {action}"}, status=400)
            
        if not cmd:
            return web.json_response({"error": "Missing parameters"}, status=400)
            
        # Execute the command on the target node
        if node == "localhost":
            proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                return web.json_response({"error": stderr.decode().strip() or "Command failed"}, status=400)
        else:
            ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5", f"super@{node}", cmd]
            proc = await asyncio.create_subprocess_exec(*ssh_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                return web.json_response({"error": stderr.decode().strip() or f"SSH command failed with code {proc.returncode}"}, status=400)
                
        # Fire off a scan_tmux_sessions event on the agent to immediately refresh coordinator state
        if node != "localhost":
            # This relies on the heartbeat pushing state anyway, but we can try to force a sync if needed
            # For now, it will update within ~5s. 
            pass
            
        return web.json_response({"status": "ok"})
    except Exception as e:
        log.error(f"Error in handle_tmux_manage: {e}")
        return web.json_response({"error": str(e)}, status=500)

async def handle_set_target(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session = data.get("session", "")
        pane = data.get("pane", "")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node = data.get("node") or request.query.get("node", "")
        
        write_voice_targets(node, socket_name, session, pane)
        return web.json_response({"status": "success", "session": session, "pane": pane, "socket": socket_name, "node": node})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_upload_clipboard_image(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        img_data_base64 = data.get("image_base64", "")
        if "," in img_data_base64:
            img_data_base64 = img_data_base64.split(",", 1)[1]
        
        img_bytes = base64.b64decode(img_data_base64)
        img_dir = "/tmp/clipboard_images"
        os.makedirs(img_dir, exist_ok=True)
        
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
        filename = f"screenshot_{timestamp_str}.png"
        filepath = os.path.join(img_dir, filename)
        
        with open(filepath, "wb") as f:
            f.write(img_bytes)
        
        # Save to latest_image.png for virtual wl-paste fallback
        latest_filepath = os.path.join(img_dir, "latest_image.png")
        try:
            with open(latest_filepath, "wb") as f:
                f.write(img_bytes)
        except Exception:
            pass
            
        # 1. Populate Wayland System Clipboard
        try:
            env = dict(os.environ)
            env['XDG_RUNTIME_DIR'] = '/run/user/1000'
            env['WAYLAND_DISPLAY'] = 'wayland-1'
            env['DISPLAY'] = ':1'
            proc = subprocess.Popen(['wl-copy', '--type', 'image/png'], stdin=subprocess.PIPE, env=env)
            proc.communicate(input=img_bytes, timeout=3)
        except Exception:
            pass
            
        import asyncio
        await asyncio.sleep(0.5)
            
        # 2. Send Ctrl+V to active tmux target
        try:
            req_session = data.get("session", "")
            req_pane = data.get("pane", "")
            req_socket = data.get("socket", "")
            req_node = data.get("node", "")

            session_file = Path.home() / ".config/unix-hub/voice/target_session"
            pane_file = Path.home() / ".config/unix-hub/voice/target_pane"
            socket_file = Path.home() / ".config/unix-hub/voice/target_socket"
            node_file = Path.home() / ".config/unix-hub/voice/target_node"
            
            socket_name = req_socket
            if not socket_name and socket_file.exists():
                socket_name = socket_file.read_text().strip()
                
            node_name = req_node
            if not node_name and node_file.exists():
                node_name = node_file.read_text().strip()
            if not node_name:
                node_name = "local"
                
            target = ""
            if req_session:
                target = req_session
                if req_pane:
                    target += ":" + req_pane
            elif session_file.exists():
                target = session_file.read_text().strip()
                if pane_file.exists() and pane_file.read_text().strip():
                    target += ":" + pane_file.read_text().strip()

            if node_name != "local" and node_name != "localhost" and node_name != "127.0.0.1":
                # REMOTE EXECUTION
                remote_script = f"""
mkdir -p /tmp/clipboard_images
base64 -d > /tmp/clipboard_images/latest_image.png
sleep 0.5
TMUX_CMD="tmux -L {socket_name}"
if [ "{socket_name}" = "default" ] || [ -z "{socket_name}" ]; then
    TMUX_CMD="tmux"
fi
for pane in $($TMUX_CMD list-panes -a -F "#{{pane_id}}" | sort -u); do
    $TMUX_CMD send-keys -t "$pane" C-v
done
"""
                if target:
                    remote_script += f"\n$TMUX_CMD display-message -t '{target}' '📷 Image synced across network to node {node_name}!' || true"
                else:
                    remote_script += f"\n$TMUX_CMD display-message '📷 Image synced across network to node {node_name}!' || true"
                    
                # Guarantee clean, standard base64 for the remote base64 -d command
                safe_b64 = base64.b64encode(img_bytes).decode('ascii')
                await run_node_cmd(node_name, ["bash", "-c", remote_script], stdin_data=safe_b64)
            else:
                # LOCAL EXECUTION
                cmd = ['tmux']
                if socket_name and socket_name != "default":
                    cmd.extend(['-L', socket_name])
                
                # Logic execution: Broadcast Ctrl+V to ALL panes GLOBALLY to guarantee the correct agy intercepts it
                res_panes = subprocess.run(cmd + ["list-panes", "-a", "-F", "#{pane_id}"], capture_output=True, text=True, timeout=1)
                if res_panes.returncode == 0:
                    unique_panes = set(line.strip() for line in res_panes.stdout.splitlines() if line.strip())
                    for pane_id in unique_panes:
                        subprocess.run(cmd + ["send-keys", "-t", pane_id, "C-v"], timeout=1)
                
                # Visual feedback: Display a success message in the tmux status line
                if target:
                    subprocess.run(cmd + ["display-message", "-t", target, "📷 Image synced to headless clipboard! agy processing attachment..."], timeout=1)
                else:
                    subprocess.run(cmd + ["display-message", "📷 Image synced to headless clipboard! agy processing attachment..."], timeout=1)
        except Exception:
            pass
            
        return web.json_response({
            "status": "ok",
            "filepath": filepath,
            "filename": filename,
            "bytes": len(img_bytes)
        })
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_load_profile(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        profile_name = data.get("profile")
        socket_name = data.get("socket") or "default"
        node_id = data.get("node") or "local"
        
        if not profile_name:
            return web.json_response({"status": "error", "message": "Missing profile name"}, status=400)
            
        mgr_cmd = ["python3", f"{os.path.expanduser('~')}/.config/tmux/scripts/workspace_manager.py", "load", profile_name]
        exec_cmd = ["env", f"TMUX_SOCKET={socket_name}"] + mgr_cmd
        code, stdout, stderr = await run_node_cmd(node_id, exec_cmd)
        
        if code == 0:
            return web.json_response({"status": "ok"})
        else:
            return web.json_response({"status": "error", "message": f"Failed to load profile: {stderr}"}, status=500)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_save_profile_tmux(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        profile_name = data.get("profile")
        socket_name = data.get("socket") or "default"
        node_id = data.get("node") or "local"
        
        if not profile_name:
            return web.json_response({"status": "error", "message": "Missing profile name"}, status=400)
            
        mgr_cmd = ["python3", f"{os.path.expanduser('~')}/.config/tmux/scripts/workspace_manager.py", "save", profile_name]
        exec_cmd = ["env", f"TMUX_SOCKET={socket_name}"] + mgr_cmd
        code, stdout, stderr = await run_node_cmd(node_id, exec_cmd)
        
        if code == 0:
            return web.json_response({"status": "ok"})
        else:
            return web.json_response({"status": "error", "message": f"Failed to save profile: {stderr}"}, status=500)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def run_node_cmd(node_id: str, cmd_args: list[str], stdin_data: str = None) -> tuple[int, str, str]:
    is_remote = False
    node_ip = None
    key_auth = True
    
    DEFAULT_NODES = {
        "bl": {"ip": "100.123.153.75", "key_auth": True},
        "zb": {"ip": "100.93.224.14", "key_auth": True},
        "tp": {"ip": "100.64.120.18", "key_auth": False},
        "inspiron": {"ip": "100.99.226.97", "key_auth": True}
    }
    
    import socket
    if node_id and node_id != "local" and node_id != socket.gethostname():
        is_remote = True
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                    if resp.status == 200:
                        state = await resp.json()
                        nodes = state.get("nodes", {})
                        if node_id in nodes:
                            node_ip = nodes[node_id].get("ip")
        except Exception:
            pass
            
        if not node_ip and node_id in DEFAULT_NODES:
            node_ip = DEFAULT_NODES[node_id]["ip"]
            
        if node_id in DEFAULT_NODES:
            key_auth = DEFAULT_NODES[node_id].get("key_auth", False)

    if is_remote and node_ip:
        import time
        cache_entry = NODE_STATUS_CACHE.get(node_id)
        if cache_entry:
            is_online, last_checked = cache_entry
            now = time.time()
            ttl = 60.0 if is_online else 15.0
            if now - last_checked < ttl:
                if not is_online:
                    return -1, "", f"Node {node_id} is offline"

        ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=3"]
        import shlex
        if not key_auth:
            ssh_opts += ["-o", "PubkeyAuthentication=no"]
            cmd = ["sshpass", "-p", "2222", "ssh"] + ssh_opts + [f"super@{node_ip}", shlex.join(cmd_args)]
        else:
            cmd = ["ssh"] + ssh_opts + [f"super@{node_ip}", shlex.join(cmd_args)]
    else:
        cmd = cmd_args

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        if stdin_data is not None:
            stdout, stderr = await proc.communicate(input=stdin_data.encode("utf-8"))
        else:
            stdout, stderr = await proc.communicate()
            
        if is_remote and node_ip:
            import time
            NODE_STATUS_CACHE[node_id] = (True, time.time())
            
        return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")
    except Exception as e:
        if is_remote and node_ip:
            import time
            NODE_STATUS_CACHE[node_id] = (False, time.time())
        return -1, "", str(e)


async def handle_list_obsidian_plugins(request: web.Request) -> web.Response:
    plugins_dir = Path("/home/super/Documents/mya/.obsidian/plugins")
    results = []
    if plugins_dir.exists():
        for p_dir in plugins_dir.iterdir():
            if p_dir.is_dir():
                manifest_file = p_dir / "manifest.json"
                if manifest_file.exists():
                    try:
                        with open(manifest_file, "r") as f:
                            data = json.load(f)
                            data["dir_name"] = p_dir.name
                            data["has_main"] = (p_dir / "main.js").exists()
                            results.append(data)
                    except Exception:
                        pass
    return web.json_response({"plugins": results})


async def handle_obsidian_ipc_websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    log.info("Obsidian Electron IPC WebSocket proxy connected.")

    async for msg in ws:
        if msg.type == WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
                channel = data.get("channel", "")
                payload = data.get("payload", {})

                if channel == "get-version":
                    await ws.send_json({"channel": "version", "response": "1.13.4"})
                elif channel == "vault-save":
                    path_str = payload.get("path", "")
                    content = payload.get("content", "")
                    vault_name = payload.get("vault", "mya")
                    target = (Path("/home/super/Documents") / vault_name / path_str).resolve()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, "w", encoding="utf-8") as f:
                        f.write(content)
                    await ws.send_json({"channel": "vault-saved", "status": "ok", "path": path_str})
                else:
                    await ws.send_json({"channel": channel, "response": "ack", "payload": payload})
            except Exception as e:
                await ws.send_json({"error": str(e)})

    log.info("Obsidian Electron IPC WebSocket disconnected.")
    return ws


async def handle_list_vaults(request: web.Request) -> web.Response:
    vaults_dir = Path("/home/super/Documents")
    results = []
    if vaults_dir.exists():
        for d in vaults_dir.iterdir():
            if d.is_dir() and not d.name.startswith("."):
                is_obsidian = (d / ".obsidian").exists()
                results.append({
                    "name": d.name,
                    "path": str(d),
                    "is_obsidian": is_obsidian
                })
    return web.json_response({"vaults": results})


async def handle_create_vault(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    vault_name = data.get("name", "").strip()
    if not vault_name or any(c in vault_name for c in "/\\.."):
        return web.json_response({"error": "Invalid vault name"}, status=400)
    
    new_vault_dir = Path("/home/super/Documents") / vault_name
    new_vault_dir.mkdir(parents=True, exist_ok=True)
    (new_vault_dir / ".obsidian").mkdir(exist_ok=True)
    (new_vault_dir / ".obsidian" / "plugins").mkdir(parents=True, exist_ok=True)
    
    # Create default starter note
    starter_note = new_vault_dir / "AGENTS.md"
    if not starter_note.exists():
        with open(starter_note, "w", encoding="utf-8") as f:
            f.write(f"# Vault: {vault_name}\n\nSystem notes and agent guidelines for {vault_name}.\n")
            
    return web.json_response({"status": "created", "name": vault_name, "path": str(new_vault_dir)})


async def handle_save_vault_file(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    rel_path = data.get("path", "")
    content = data.get("content", "")
    vault_name = data.get("vault", "mya").strip() or "mya"
    if not rel_path:
        return web.json_response({"error": "Missing path"}, status=400)
        
    vault_base = (Path("/home/super/Documents") / vault_name).resolve()
    target = (vault_base / rel_path).resolve()
    if not str(target).startswith(str(vault_base)):
        return web.json_response({"error": "Access denied"}, status=403)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return web.json_response({"status": "saved", "path": rel_path, "vault": vault_name})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def handle_list_vault_files(request: web.Request) -> web.Response:
    vault_name = request.query.get("vault", "mya").strip() or "mya"
    vault_dir = (Path("/home/super/Documents") / vault_name).resolve()
    files = []
    if vault_dir.exists():
        for path in vault_dir.glob("**/*"):
            if path.is_file() and not any(part.startswith(".") for part in path.parts):
                rel_path = str(path.relative_to(vault_dir))
                files.append({
                    "name": path.name,
                    "rel_path": rel_path,
                    "ext": path.suffix.lstrip(".").lower()
                })
    return web.json_response({"files": files, "vault": vault_name})


async def handle_get_vault_file(request: web.Request) -> web.Response:
    rel_path = request.query.get("path", "")
    vault_name = request.query.get("vault", "mya").strip() or "mya"
    if not rel_path:
        return web.json_response({"error": "Missing path"}, status=400)
    vault_base = (Path("/home/super/Documents") / vault_name).resolve()
    target = (vault_base / rel_path).resolve()
    if not str(target).startswith(str(vault_base)):
        return web.json_response({"error": "Access denied"}, status=403)
    if target.exists() and target.is_file():
        try:
            with open(target, "r", encoding="utf-8") as f:
                return web.json_response({"path": rel_path, "content": f.read(), "vault": vault_name})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)
    return web.json_response({"error": "File not found"}, status=404)


async def handle_list_plugins(request: web.Request) -> web.Response:
    node_id = request.query.get("node", "")
    import socket
    is_remote = False
    if node_id and node_id != "local" and node_id != socket.gethostname():
        is_remote = True
        
    if is_remote:
        python_script = """import glob, json, os
plugins_dir = os.path.expanduser("~/.gemini/antigravity-cli/plugins")
plugins = []
if os.path.exists(plugins_dir):
    for f in glob.glob(os.path.join(plugins_dir, "*.json")):
        try:
            with open(f, "r") as fh:
                plugins.append({"name": os.path.splitext(os.path.basename(f))[0], "filename": os.path.basename(f), "content": json.load(fh)})
        except Exception as e:
            plugins.append({"name": os.path.splitext(os.path.basename(f))[0], "filename": os.path.basename(f), "error": str(e)})
print(json.dumps({"plugins": plugins}))
"""
        code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
        if code == 0:
            try:
                res_data = json.loads(stdout)
                return web.json_response(res_data)
            except Exception as e:
                return web.json_response({"error": f"Failed to parse remote output: {str(e)}", "stdout": stdout, "stderr": stderr}, status=500)
        else:
            return web.json_response({"error": f"Failed to list remote plugins: {stderr}"}, status=500)
    else:
        plugins_dir = Path.home() / ".gemini/antigravity-cli/plugins"
        plugins = []
        if plugins_dir.exists():
            for file in plugins_dir.glob("*.json"):
                try:
                    content = file.read_text(encoding="utf-8")
                    plugins.append({
                        "name": file.stem,
                        "filename": file.name,
                        "content": json.loads(content)
                    })
                except Exception as e:
                    plugins.append({
                        "name": file.stem,
                        "filename": file.name,
                        "error": str(e)
                    })
        return web.json_response({"plugins": plugins})


async def handle_save_plugin(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        filename = data.get("filename")
        content = data.get("content")
        node_id = data.get("node", "")
        
        if not filename or not filename.endswith(".json") or "/" in filename or ".." in filename or "\\" in filename:
            return web.json_response({"error": "Invalid filename"}, status=400)
            
        if isinstance(content, str):
            json.loads(content)
            json_str = content
        else:
            json_str = json.dumps(content, indent=2)
            
        import socket
        is_remote = False
        if node_id and node_id != "local" and node_id != socket.gethostname():
            is_remote = True
            
        if is_remote:
            remote_cmd = f"mkdir -p ~/.gemini/antigravity-cli/plugins && cat > ~/.gemini/antigravity-cli/plugins/{filename}"
            code, stdout, stderr = await run_node_cmd(node_id, ["sh", "-c", f"\"{remote_cmd}\""], stdin_data=json_str)
            if code != 0:
                return web.json_response({"error": f"Failed to save remote plugin: {stderr}"}, status=500)
            return web.json_response({"status": "success", "filename": filename})
        else:
            plugins_dir = Path.home() / ".gemini/antigravity-cli/plugins"
            plugins_dir.mkdir(parents=True, exist_ok=True)
            target_file = plugins_dir / filename
            target_file.write_text(json_str, encoding="utf-8")
            return web.json_response({"status": "success", "filename": filename})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def handle_delete_plugin(request: web.Request) -> web.Response:
    try:
        filename = request.match_info.get("filename")
        node_id = request.query.get("node", "")
        
        if not filename or not filename.endswith(".json") or "/" in filename or ".." in filename or "\\" in filename:
            return web.json_response({"error": "Invalid filename"}, status=400)
            
        import socket
        is_remote = False
        if node_id and node_id != "local" and node_id != socket.gethostname():
            is_remote = True
            
        if is_remote:
            remote_cmd = f"rm -f ~/.gemini/antigravity-cli/plugins/{filename}"
            code, stdout, stderr = await run_node_cmd(node_id, ["sh", "-c", f"\"{remote_cmd}\""])
            if code != 0:
                return web.json_response({"error": f"Failed to delete remote plugin: {stderr}"}, status=500)
            return web.json_response({"status": "success", "filename": filename})
        else:
            target_file = Path.home() / ".gemini/antigravity-cli/plugins" / filename
            if target_file.exists():
                target_file.unlink()
                return web.json_response({"status": "success", "filename": filename})
            else:
                return web.json_response({"error": "File not found"}, status=404)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_workspace_themes(request: web.Request) -> web.Response:
    themes = list(tmux_workspace_bridge.THEMES.keys())
    # Read host system theme configuration from ~/.config/term_configurator/theme.json or system store
    current_theme = "Catppuccin Mocha"
    try:
        cfg_path = os.path.expanduser("~/.config/term_configurator/theme.json")
        if os.path.exists(cfg_path):
            with open(cfg_path, "r") as f:
                data = json.load(f)
                current_theme = data.get("theme", current_theme)
    except Exception:
        pass
    return web.json_response({
        "themes": themes,
        "current_theme": current_theme,
        "palette": tmux_workspace_bridge.THEMES
    })

async def handle_workspace_layouts(request: web.Request) -> web.Response:
    layouts = list(tmux_workspace_bridge.get_layouts().keys())
    return web.json_response({"layouts": layouts})

async def handle_tmux_windows(request: web.Request) -> web.Response:
    try:
        bridge = tmux_workspace_bridge.TmuxWorkspaceBridge("main")
        status = bridge.get_status()
        windows = status.get("windows", [])
        return web.json_response({"windows": windows})
    except Exception as e:
        return web.json_response({"windows": [
            {"name": "main", "index": 0, "active": True},
            {"name": "logs", "index": 1, "active": False},
            {"name": "harness", "index": 2, "active": False}
        ]})

async def handle_workspace_apply_theme(request: web.Request) -> web.Response:
    data = await request.json()
    workspace_id = data.get("workspace_id", "global")
    theme = data.get("theme")
    if not theme:
        return web.json_response({"error": "No theme provided"}, status=400)
    
    bridge = tmux_workspace_bridge.TmuxWorkspaceBridge(workspace_id)
    bridge.init_workspace()
    success = bridge.apply_theme(theme)
    return web.json_response({"success": success})

async def handle_workspace_apply_layout(request: web.Request) -> web.Response:
    data = await request.json()
    workspace_id = data.get("workspace_id", "global")
    layout = data.get("layout")
    if not layout:
        return web.json_response({"error": "No layout provided"}, status=400)
        
    bridge = tmux_workspace_bridge.TmuxWorkspaceBridge(workspace_id)
    bridge.init_workspace()
    success = bridge.apply_layout(layout)
    return web.json_response({"success": success})


async def handle_session_size(request: web.Request) -> web.Response:
    session_name = request.query.get("session", "global")
    node_id = request.query.get("node", "")
    socket_name = request.query.get("socket", "")
    
    cols = 120
    rows = 30
    try:
        output = await run_tmux_cmd(node_id, socket_name, ["display-message", "-t", session_name, "-p", "#{window_width} #{window_height}"])
        c, r = output.strip().split()
        cols = int(c)
        rows = int(r)
    except Exception:
        pass
        
    return web.json_response({"cols": cols, "rows": rows})


async def handle_tmux_tree(request: web.Request) -> web.Response:
    socket_name = request.query.get("socket", "")
    node_id = request.query.get("node", "")
    
    import aiohttp
    coordinator_state = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    coordinator_state = await resp.json()
    except Exception:
        pass

    if coordinator_state:
        nodes = coordinator_state.get("nodes", {})
        target_node = node_id if node_id else "local"
        if target_node in nodes:
            node_info = nodes[target_node]
            terminals = node_info.get("terminals", [])
            
            for term in terminals:
                if term.get("socket") == socket_name and term.get("tree"):
                    return web.json_response({"tree": term.get("tree")})

    try:
        # Fetch windows (with zoomed flag and @current_layout option)
        win_output = await run_tmux_cmd(node_id, socket_name, ["list-windows", "-a", "-F", "#{session_name}___#{window_index}___#{window_name}___#{window_active}___#{window_zoomed_flag}___#{@current_layout}"])
        # Fetch panes
        pane_output = await run_tmux_cmd(node_id, socket_name, ["list-panes", "-a", "-F", "#{session_name}___#{window_index}___#{pane_index}___#{pane_active}___#{pane_title}"])
        
        windows = {}
        for line in win_output.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("___", 5)
            if len(parts) >= 4:
                sess, idx, name, active = parts[:4]
                zoomed = False
                layout = ""
                if len(parts) >= 5:
                    zoomed = (parts[4] == "1")
                if len(parts) >= 6:
                    layout = parts[5].strip()
                key = f"{sess}:{idx}"
                windows[key] = {
                    "name": name,
                    "index": idx,
                    "active": active == "1",
                    "zoomed": zoomed,
                    "layout": layout,
                    "panes": []
                }
                
        for line in pane_output.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("___", 4)
            if len(parts) == 5:
                sess, win_idx, pane_idx, pane_active, pane_title = parts
                key = f"{sess}:{win_idx}"
                if key in windows:
                    windows[key]["panes"].append({
                        "index": pane_idx,
                        "active": pane_active == "1",
                        "title": pane_title
                    })
                    
        tree = {}
        for key, win_info in windows.items():
            sess = key.split(":", 1)[0]
            if sess not in tree:
                tree[sess] = []
            tree[sess].append(win_info)
            
        return web.json_response({"tree": tree})
    except Exception as e:
        return web.json_response({"tree": {}, "error": str(e)})


async def handle_select_window(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session = data.get("session")
        window = data.get("window")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node_id = data.get("node") or request.query.get("node", "")
        
        if not session or window is None:
            return web.json_response({"status": "error", "message": "Missing session or window"}, status=400)
            
        await run_tmux_cmd(node_id, socket_name, ["select-window", "-t", f"{session}:{window}"])
        
        # Query active pane ID of the selected window and update targets
        try:
            pane_id_out = await run_tmux_cmd(node_id, socket_name, ["display-message", "-t", f"{session}:{window}", "-p", "#{pane_id}"])
            resolved_pane_id = pane_id_out.strip()
            if resolved_pane_id:
                write_voice_targets(node_id, socket_name, session, resolved_pane_id)
        except Exception as e:
            log.warning(f"Failed to write target files in handle_select_window: {e}")
            
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_select_pane(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session = data.get("session")
        window = data.get("window")
        pane = data.get("pane")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node_id = data.get("node") or request.query.get("node", "")
        
        if not session or window is None or pane is None:
            return web.json_response({"status": "error", "message": "Missing session, window, or pane"}, status=400)
            
        await run_tmux_cmd(node_id, socket_name, ["select-pane", "-t", f"{session}:{window}.{pane}"])
        await run_tmux_cmd(node_id, socket_name, ["select-window", "-t", f"{session}:{window}"])
        
        # Query global pane ID (e.g. %42) and update targets
        try:
            pane_id_out = await run_tmux_cmd(node_id, socket_name, ["display-message", "-t", f"{session}:{window}.{pane}", "-p", "#{pane_id}"])
            resolved_pane_id = pane_id_out.strip()
            if resolved_pane_id:
                write_voice_targets(node_id, socket_name, session, resolved_pane_id)
        except Exception as e:
            log.warning(f"Failed to write target files in handle_select_pane: {e}")
            
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_toggle_max(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session = data.get("session")
        window = data.get("window")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node_id = data.get("node") or request.query.get("node", "")
        
        if not session or window is None:
            return web.json_response({"status": "error", "message": "Missing session or window"}, status=400)
            
        target = f"{session}:{window}"
        # Query current layout
        current_layout = ""
        try:
            val = await run_tmux_cmd(node_id, socket_name, ["show-option", "-w", "-v", "-t", target, "@current_layout"])
            current_layout = val.strip()
        except Exception:
            pass
            
        # Determine next layout
        next_layout = "tile-left" if current_layout == "max" else "max"
        
        # Set next layout
        await run_tmux_cmd(node_id, socket_name, ["set-option", "-w", "-t", target, "@current_layout", next_layout])
        
        # Execute awesomemux layout command (run-shell inside tmux runs it on target host)
        await run_tmux_cmd(node_id, socket_name, [
            "run-shell", 
            f"python3 $HOME/.config/tmux/scripts/awesomemux.py layout '{target}'"
        ])
        
        return web.json_response({"status": "ok", "layout": next_layout})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_apply_preset_layout(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        layout_name = data.get("layout")
        session_name = data.get("session")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node_id = data.get("node") or request.query.get("node", "")
        window_name = data.get("window_name") or layout_name
        
        if not layout_name or not session_name:
            return web.json_response({"status": "error", "message": "Missing layout or session"}, status=400)
            
        import shlex
        mgr_cmd = [
            "bash", f"{os.path.expanduser('~')}/.config/tmux/scripts/layout_manager.sh",
            layout_name, window_name, "", session_name
        ]
        exec_cmd = ["env", f"TMUX_SOCKET={socket_name}"] + mgr_cmd
        code, stdout, stderr = await run_node_cmd(node_id, exec_cmd)
        
        if code == 0:
            return web.json_response({"status": "ok"})
        else:
            return web.json_response({"status": "error", "message": f"Failed to apply layout: {stderr}"}, status=500)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_cycle_layout(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session = data.get("session")
        window = data.get("window")
        socket_name = data.get("socket") or request.query.get("socket", "")
        node_id = data.get("node") or request.query.get("node", "")
        
        if not session or window is None:
            return web.json_response({"status": "error", "message": "Missing session or window"}, status=400)
            
        mgr_cmd = ["bash", f"{os.path.expanduser('~')}/.config/tmux/scripts/cycle_layout.sh", session, window]
        exec_cmd = ["env", f"TMUX_SOCKET={socket_name}"] + mgr_cmd
        code, stdout, stderr = await run_node_cmd(node_id, exec_cmd)
        
        if code == 0:
            target = f"{session}:{window}"
            val = await run_tmux_cmd(node_id, socket_name, ["show-option", "-w", "-v", "-t", target, "@current_layout"])
            next_layout = val.strip() or "tiled"
            return web.json_response({"status": "ok", "layout": next_layout})
        else:
            return web.json_response({"status": "error", "message": f"Failed to cycle layout: {stderr}"}, status=500)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_tmux_websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    import pty
    import fcntl
    import termios
    import struct
    import socket

    node_id = request.query.get("node", "")
    socket_name = request.query.get("socket", "")
    session_name = request.query.get("session", "global")
    if not session_name or session_name in ("null", "undefined"):
        try:
            output = await run_tmux_cmd(node_id, socket_name, ["display-message", "-p", "#S"])
            session_name = output.strip()
        except Exception:
            session_name = "global"
        if not session_name:
            session_name = "global"
    
    # Check if remote
    is_remote = False
    node_ip = None
    key_auth = True
    
    DEFAULT_NODES = {
        "bl": {"ip": "100.123.153.75", "key_auth": True},
        "zb": {"ip": "100.93.224.14", "key_auth": True},
        "tp": {"ip": "100.64.120.18", "key_auth": False},
        "inspiron": {"ip": "100.99.226.97", "key_auth": True}
    }
    
    if node_id and node_id != "local" and node_id != socket.gethostname():
        is_remote = True
        # Resolve from coordinator state
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                    if resp.status == 200:
                        state = await resp.json()
                        nodes = state.get("nodes", {})
                        if node_id in nodes:
                            node_ip = nodes[node_id].get("ip")
        except Exception:
            pass
            
        # Fallback to DEFAULT_NODES
        if not node_ip and node_id in DEFAULT_NODES:
            node_ip = DEFAULT_NODES[node_id]["ip"]
            
        if node_id in DEFAULT_NODES:
            key_auth = DEFAULT_NODES[node_id].get("key_auth", False)
            
    if is_remote and node_ip:
        await ws.send_str(f"\r\n\033[1;36mConnecting to remote node '{node_id}' ({node_ip})...\033[0m\r\n")
        import time
        cache_entry = NODE_STATUS_CACHE.get(node_id)
        if cache_entry:
            is_online, last_checked = cache_entry
            now = time.time()
            ttl = 60.0 if is_online else 15.0
            if now - last_checked < ttl:
                if not is_online:
                    await ws.send_str(f"\033[1;33mWarning: Node '{node_id}' is cached as offline. Attempting connection anyway...\033[0m\r\n")
                    log.info(f"Node '{node_id}' is cached as offline, but proceeding with connection attempt anyway.")
    else:
        await ws.send_str(f"\r\n\033[1;36mConnecting to local session '{session_name}'...\033[0m\r\n")


    cols = request.query.get("cols")
    rows = request.query.get("rows")

    try:
        output = await run_tmux_cmd(node_id, socket_name, ["display-message", "-t", session_name, "-p", "#{window_width} #{window_height}"])
        host_c, host_r = output.strip().split()
        cols = host_c
        rows = host_r
        log.info(f"Using host tmux session size: {cols}x{rows}")
    except Exception as e:
        log.warning(f"Could not get host tmux size, falling back to frontend requested size: {e}")

    master_fd, slave_fd = pty.openpty()

    try:
        c = int(cols) if cols else 80
        r = int(rows) if rows else 24
        winsize = struct.pack("HHHH", r, c, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
        log.info(f"Initialized PTY size to {c}x{r}")
    except Exception as e:
        log.error(f"Error setting initial PTY size: {e}")

    env = os.environ.copy()
    env.pop("TMUX", None)
    env["PULSE_SERVER"] = PULSE_SERVER
    env["DISPLAY"]      = DISPLAY
    env["TERM"]         = "xterm-256color"

    if is_remote and node_ip:
        # Construct SSH command to run tmux remotely
        ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5"]
        tmux_cmd = ["tmux"]
        if socket_name:
            tmux_cmd.extend(["-L", socket_name])
        tmux_cmd.extend(["new-session", "-A", "-s", session_name])
        
        import shlex
        if not key_auth:
            ssh_opts += ["-o", "PubkeyAuthentication=no"]
            cmd = ["sshpass", "-p", "2222", "ssh"] + ssh_opts + [f"super@{node_ip}", "-tt", f"env TERM=xterm-256color {shlex.join(tmux_cmd)}"]
        else:
            cmd = ["ssh"] + ssh_opts + [f"super@{node_ip}", "-tt", f"env TERM=xterm-256color {shlex.join(tmux_cmd)}"]
        log.info(f"Connecting to remote tmux session '{session_name}' on node '{node_id}' ({node_ip}) via SSH...")
    else:
        cmd = ["tmux"]
        if socket_name:
            cmd.extend(["-L", socket_name])
        cmd.extend(["new-session", "-A", "-s", session_name])
        log.info(f"Connecting to local tmux session '{session_name}' on socket '{socket_name}'...")

    # Ensure tmux does not constrain window size to this client
    try:
        await run_tmux_cmd(node_id, socket_name, ["set-option", "-w", "-g", "window-size", "latest"])
    except Exception as e:
        log.warning(f"Failed to set global window-size option: {e}")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        env=env,
        preexec_fn=os.setsid
    )

    os.close(slave_fd)

    async def read_pty_task():
        loop = asyncio.get_running_loop()
        try:
            first_read = True
            while not ws.closed:
                data = await loop.run_in_executor(None, os.read, master_fd, 8192)
                if not data:
                    break
                if first_read:
                    first_read = False
                    if is_remote and node_ip:
                        import time
                        NODE_STATUS_CACHE[node_id] = (True, time.time())
                await ws.send_str(data.decode("utf-8", errors="ignore"))
        except OSError:
            pass
        except Exception as e:
            logging.error(f"Error reading from PTY: {e}")
        finally:
            if not ws.closed:
                await ws.close()

    async def write_pty_task():
        loop = asyncio.get_running_loop()
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    data = msg.data
                    cmd = None
                    data_stripped = data.strip() if data else ""
                    if data_stripped.startswith("{") and data_stripped.endswith("}"):
                        try:
                            cmd = json.loads(data_stripped)
                        except Exception as e:
                            log.error(f"Error decoding JSON message: {e}")
                            pass
                    
                    if cmd and isinstance(cmd, dict):
                        try:
                            if cmd.get("type") == "resize":
                                cols = cmd.get("cols", 80)
                                rows = cmd.get("rows", 24)
                                winsize = struct.pack("HHHH", rows, cols, 0, 0)
                                fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
                                import signal
                                try:
                                    proc.send_signal(signal.SIGWINCH)
                                except Exception as e:
                                    log.debug(f"Failed to send SIGWINCH to subprocess: {e}")
                                continue
                            elif cmd.get("type") == "action":
                                action = cmd.get("action")
                                log.info(f"WebSocket received action: {action} for session: {session_name} (remote={is_remote})")
                                
                                if is_remote and node_ip:
                                    ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5"]
                                    if not key_auth:
                                        ssh_opts += ["-o", "PubkeyAuthentication=no"]
                                        ssh_prefix = ["sshpass", "-p", "2222", "ssh"] + ssh_opts + [f"super@{node_ip}"]
                                    else:
                                        ssh_prefix = ["ssh"] + ssh_opts + [f"super@{node_ip}"]
                                else:
                                    ssh_prefix = []

                                tmux_prefix = ["tmux"]
                                if socket_name:
                                    tmux_prefix.extend(["-L", socket_name])

                                if action == "next-pane":
                                    cmd_args = ssh_prefix + tmux_prefix + ["select-pane", "-t", f"{session_name}:.+"]
                                elif action == "zoom":
                                    cmd_args = ssh_prefix + tmux_prefix + ["resize-pane", "-Z", "-t", f"{session_name}:"]
                                elif action == "scroll":
                                    cmd_args = ssh_prefix + tmux_prefix + ["copy-mode", "-t", f"{session_name}:"]
                                elif action == "new-window":
                                    cmd_args = ssh_prefix + tmux_prefix + ["new-window", "-t", f"{session_name}:"]
                                elif action == "prev-window":
                                    cmd_args = ssh_prefix + tmux_prefix + ["previous-window", "-t", f"{session_name}:"]
                                elif action == "next-window":
                                    cmd_args = ssh_prefix + tmux_prefix + ["next-window", "-t", f"{session_name}:"]
                                elif action == "split-vertical":
                                    cmd_args = ssh_prefix + tmux_prefix + ["split-window", "-h", "-t", f"{session_name}:"]
                                elif action == "split-horizontal":
                                    cmd_args = ssh_prefix + tmux_prefix + ["split-window", "-v", "-t", f"{session_name}:"]
                                elif action == "cycle-layout":
                                    cmd_args = ssh_prefix + tmux_prefix + ["run-shell", "bash $HOME/.config/tmux/scripts/cycle_layout.sh"]
                                elif action == "kill-pane":
                                    cmd_args = ssh_prefix + tmux_prefix + ["kill-pane", "-t", f"{session_name}:"]
                                elif action == "detach-client":
                                    cmd_args = ssh_prefix + tmux_prefix + ["detach-client", "-t", f"{session_name}:"]
                                elif action == "rename-window":
                                    cmd_args = ssh_prefix + tmux_prefix + ["command-prompt", "-t", f"{session_name}:", "-I", "#W", "rename-window '%%'"]
                                elif action == "choose-session":
                                    cmd_args = ssh_prefix + tmux_prefix + ["choose-tree", "-s", "-t", f"{session_name}:"]
                                else:
                                    cmd_args = None

                                if cmd_args:
                                    if is_remote and node_ip:
                                        import shlex
                                        ssh_len = len(ssh_prefix)
                                        remote_cmd = shlex.join(cmd_args[ssh_len:])
                                        cmd_args = cmd_args[:ssh_len] + [remote_cmd]
                                    log.info(f"Executing action command: {' '.join(cmd_args)}")
                                    await loop.run_in_executor(None, lambda: subprocess.run(cmd_args))
                                continue
                        except Exception as e:
                            log.error(f"Error processing JSON command: {e}")
                            pass
                    await loop.run_in_executor(None, os.write, master_fd, data.encode("utf-8"))
        except Exception as e:
            logging.error(f"Error writing to PTY: {e}")

    read_task = asyncio.create_task(read_pty_task())
    write_task = asyncio.create_task(write_pty_task())

    try:
        await asyncio.gather(read_task, write_task)
    finally:
        read_task.cancel()
        write_task.cancel()
        try:
            os.close(master_fd)
        except OSError:
            pass
        
        ret = proc.returncode
        terminated_by_us = False
        if ret is None:
            try:
                proc.terminate()
                try:
                    ret = await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    log.warning(f"Process {proc.pid} did not exit on SIGTERM. Sending SIGKILL to process group...")
                    import signal
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception as e:
                        log.debug(f"Failed to killpg process group: {e}")
                    ret = await proc.wait()
                terminated_by_us = True
            except ProcessLookupError:
                ret = -15
                
        if not terminated_by_us and is_remote and node_ip and ret is not None and ret > 0:
            import time
            NODE_STATUS_CACHE[node_id] = (False, time.time())

    return ws


async def handle_portal(request: web.Request) -> web.Response:
    user_agent = request.headers.get("User-Agent", "").lower()
    is_mobile = any(keyword in user_agent for keyword in ["mobile", "android", "iphone", "ipad", "phone"])
    if is_mobile:
        qs = request.query_string
        url = "/mobile" + ("?" + qs if qs else "")
        raise web.HTTPFound(url)
    return web.Response(text=load_template("portal.html"), content_type="text/html")


async def handle_agent_box(request: web.Request) -> web.Response:
    return web.Response(text=load_template("agent_box.html"), content_type="text/html")


async def handle_obsidian(request: web.Request) -> web.Response:
    return web.Response(text=load_template("obsidian.html"), content_type="text/html")


async def handle_obsidian_native(request: web.Request) -> web.Response:
    return web.Response(text=load_template("obsidian_native.html"), content_type="text/html")


async def handle_vnc_test(request: web.Request) -> web.Response:
    return web.Response(text=load_template("vnc_test.html"), content_type="text/html")


async def handle_protocol_sandbox(request: web.Request) -> web.Response:
    return web.Response(text=load_template("protocol_sandbox.html"), content_type="text/html")



async def handle_api_waypipe_apps(request: web.Request) -> web.Response:
    node_id = request.query.get("node_id", "local").strip()
    
    # Normalize SSH node alias to match ~/.ssh/config host names
    ssh_target = node_id.replace("node-", "").replace("node_", "").strip()

    py_cmd = "import os, json, configparser; apps = []; dirs = [os.path.expanduser('~/.local/share/applications'), '/usr/share/applications']; [(os.path.exists(d) and [apps.append({'name': c['Desktop Entry'].get('Name'), 'cmd': ' '.join(p for p in c['Desktop Entry'].get('Exec', '').split() if not p.startswith('%'))}) for f in os.listdir(d) if f.endswith('.desktop') for c in [configparser.ConfigParser(interpolation=None)] if (c.read(os.path.join(d, f)) or True) and c.has_section('Desktop Entry') and c['Desktop Entry'].get('NoDisplay', 'false').lower() != 'true' and c['Desktop Entry'].get('Terminal', 'false').lower() != 'true' and c['Desktop Entry'].get('Name') and c['Desktop Entry'].get('Exec')]) for d in dirs]; apps.sort(key=lambda x: x['name']); print(json.dumps(apps))"
    
    try:
        if node_id in ("local", "localhost", "127.0.0.1"):
            proc = await asyncio.create_subprocess_exec(sys.executable, "-c", py_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            if proc.returncode == 0 and stdout.strip():
                apps = json.loads(stdout.decode('utf-8').strip())
                return web.json_response({"status": "success", "apps": apps})
        else:
            remote_cmd = f"python3 -c {json.dumps(py_cmd)}"
            proc = await asyncio.create_subprocess_exec("ssh", "-o", "ConnectTimeout=3", ssh_target, remote_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.5)
            if proc.returncode == 0 and stdout.strip():
                apps = json.loads(stdout.decode('utf-8').strip())
                return web.json_response({"status": "success", "apps": apps})
    except Exception as e:
        log.error(f"Error fetching Waypipe apps for node {node_id}: {e}")

    fallback_apps = [
        {"name": "Alacritty Terminal", "cmd": "alacritty"},
        {"name": "Chromium Web Browser", "cmd": "chromium"},
        {"name": "Firefox Web Browser", "cmd": "firefox"},
        {"name": "Thunar File Manager", "cmd": "thunar"},
        {"name": "Ghostty Terminal", "cmd": "ghostty"},
        {"name": "Obsidian Notes", "cmd": "obsidian"}
    ]
    return web.json_response({"status": "success", "apps": fallback_apps})




async def handle_mobile_portal(request: web.Request) -> web.Response:
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return web.Response(text=load_template("mobile.html"), content_type="text/html", headers=headers)


async def handle_desktop_portal(request: web.Request) -> web.Response:
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return web.Response(text=load_template("desktop.html"), content_type="text/html", headers=headers)


async def handle_manifest(request: web.Request) -> web.Response:
    manifest_data = {
        "name": "unix-hub Companion",
        "short_name": "Audio Bridge",
        "start_url": "/mobile",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#07070a",
        "theme_color": "#7c6af7",
        "icons": [
            {
                "src": "/icon-128.png",
                "sizes": "128x128",
                "type": "image/png"
            },
            {
                "src": "/icon-256.png",
                "sizes": "192x192 256x256",
                "type": "image/png"
            },
            {
                "src": "/icon.png",
                "sizes": "512x512",
                "type": "image/png"
            }
        ]
    }
    return web.json_response(manifest_data, content_type="application/manifest+json")


async def handle_service_worker(request: web.Request) -> web.Response:
    sw_code = """
self.addEventListener('install', (e) => {
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (e) => {
  // Pass-through
  e.respondWith(fetch(e.request));
});
"""
    return web.Response(text=sw_code, content_type="application/javascript")


async def handle_icon_512(request: web.Request) -> web.Response:
    path = BASE_DIR / "ui-desktop-app" / "src-tauri" / "icons" / "icon.png"
    if path.exists():
        return web.Response(body=path.read_bytes(), content_type="image/png")
    return web.Response(status=404)


async def handle_icon_256(request: web.Request) -> web.Response:
    path = BASE_DIR / "ui-desktop-app" / "src-tauri" / "icons" / "128x128@2x.png"
    if path.exists():
        return web.Response(body=path.read_bytes(), content_type="image/png")
    return web.Response(status=404)


async def handle_icon_128(request: web.Request) -> web.Response:
    path = BASE_DIR / "ui-desktop-app" / "src-tauri" / "icons" / "128x128.png"
    if path.exists():
        return web.Response(body=path.read_bytes(), content_type="image/png")
    return web.Response(status=404)



async def handle_vnc(request: web.Request) -> web.Response:
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return web.Response(text=load_template("vnc.html"), content_type="text/html", headers=headers)


async def handle_terminal(request: web.Request) -> web.Response:
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return web.Response(text=load_template("terminal.html"), content_type="text/html", headers=headers)


# MOBILE_PORTAL_HTML removed (moved to templates/mobile.html)





# ── VNC / GUI Sessions & Guacamole Tunnel ─────────────────────────────────────
import time

_gui_sessions: dict[int, dict] = {}
_gui_last_sizes: dict[tuple[str, int], tuple[int, int]] = {}

def find_free_display() -> int:
    import socket
    for display in range(100, 200):
        lock_file = Path(f"/tmp/.X11-unix/X{display}")
        lock_file_tmp = Path(f"/tmp/.X{display}-lock")
        if not lock_file.exists() and not lock_file_tmp.exists():
            vnc_port = 5900 + display
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", vnc_port))
                    return display
                except OSError:
                    continue
    raise RuntimeError("No free display found in range 100-199")


WARM_RELAUNCH_GRACE_SECONDS = 60


def _spawn_gui_app(display: int, app_cmd, env: dict, width: int, height: int):
    """Spawn the target GUI application on :{display} with a per-display log file."""
    import shlex
    cmd_args = shlex.split(app_cmd) if isinstance(app_cmd, str) else list(app_cmd)
    if cmd_args and os.path.basename(cmd_args[0]).lower() in ["chromium", "chromium-browser", "google-chrome"]:
        profile_dir = f"/tmp/vnc_chrome_profile_{display}"
        cmd_args.extend([
            "--new-window",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            f"--window-size={width},{height}",
            "--window-position=0,0",
            "--autoplay-policy=no-user-gesture-required",
            "--test-type"
        ])

    log_path = f"/tmp/gui_app_{display}.log"
    log_app = open(log_path, "w")
    proc_app = subprocess.Popen(
        cmd_args,
        env=env, stdout=log_app, stderr=log_app
    )
    return proc_app, log_path


def _list_display_windows(display: int) -> list[dict]:
    """List visible top-level windows on :{display} via xdotool."""
    env = os.environ.copy()
    env["DISPLAY"] = f":{display}"
    windows = []
    try:
        res = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", ""],
            capture_output=True, text=True, timeout=1.0, env=env
        )
        if res.returncode == 0 and res.stdout.strip():
            for wid in res.stdout.strip().splitlines():
                wid = wid.strip()
                if not wid:
                    continue
                title = wid
                try:
                    t_res = subprocess.run(
                        ["xdotool", "getwindowname", wid],
                        capture_output=True, text=True, timeout=0.5, env=env
                    )
                    if t_res.returncode == 0 and t_res.stdout.strip():
                        title = t_res.stdout.strip()
                except Exception:
                    pass
                # Skip openbox root/desktop helper windows
                if title.lower() in ("openbox", "desktop"):
                    continue
                windows.append({"id": wid, "title": title})
    except Exception:
        pass
    return windows


def _read_log_tail(log_path: str, max_lines: int = 20, max_bytes: int = 4096) -> str:
    if not log_path or not os.path.exists(log_path):
        return ""
    try:
        with open(log_path, "r", errors="replace") as f:
            lines = f.readlines()
        tail = "".join(lines[-max_lines:]).strip()
        if len(tail) > max_bytes:
            tail = tail[-max_bytes:]
        return tail
    except Exception:
        return ""


def _inspect_gui_session_state(display: int, session: dict, query_windows: bool = True) -> dict:
    """Inspect process + window liveness for a GUI session and update exit metadata."""
    now = time.time()
    is_desktop = bool(session.get("is_desktop", False))
    windows = _list_display_windows(display) if query_windows else []

    proc_app = session.get("proc_app")
    rc = proc_app.poll() if proc_app is not None else None

    if not is_desktop:
        if rc is not None and (not query_windows or len(windows) == 0):
            if session.get("zero_win_since") is None:
                session["zero_win_since"] = now
            if now - session["zero_win_since"] >= 2.0:
                session["app_exited"] = True
                session["exit_code"] = rc
                if session.get("app_exit_time") is None:
                    session["app_exit_time"] = now
        elif query_windows and len(windows) > 0:
            session["zero_win_since"] = None
            if session.get("app_exited"):
                session["app_exited"] = False
                session["app_exit_time"] = None

    app_exited = bool(session.get("app_exited", False))
    exit_code = session.get("exit_code")
    exit_time = session.get("app_exit_time")
    warm_remaining = None
    if app_exited and exit_time is not None:
        warm_remaining = max(0, int(round(WARM_RELAUNCH_GRACE_SECONDS - (now - exit_time))))

    log_tail = ""
    if app_exited and exit_code not in (None, 0):
        log_tail = _read_log_tail(session.get("log_path", ""))

    return {
        "windows": windows,
        "app_exited": app_exited,
        "exit_code": exit_code,
        "warm_remaining": warm_remaining,
        "is_desktop": is_desktop,
        "log_tail": log_tail,
    }


async def start_gui_session(app_cmd: str, width: int = 1024, height: int = 768) -> dict:
    display = find_free_display()
    vnc_port = 5900 + display
    token = str(uuid.uuid4())

    env = os.environ.copy()
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("WAYLAND_SOCKET", None)
    env.pop("XDG_SESSION_TYPE", None)
    env["DISPLAY"] = f":{display}"
    env["PULSE_SERVER"] = PULSE_SERVER
    env["PULSE_SINK"] = "gui_sink"
    env["LIBGL_ALWAYS_SOFTWARE"] = "1"
    env["GDK_BACKEND"] = "x11"
    env["QT_QPA_PLATFORM"] = "xcb"
    env["ELECTRON_OZONE_PLATFORM_HINT"] = "x11"

    # Auto-ensure PulseAudio TCP protocol and direct zero-latency PipeWire links are active
    try:
        subprocess.run(["pactl", "set-default-sink", "gui_sink"], capture_output=True, env=env)
        subprocess.run(["pactl", "load-module", "module-native-protocol-tcp", "listen=0.0.0.0", "auth-anonymous=1"], capture_output=True, env=env)
        subprocess.run(["pw-link", "gui_sink:monitor_FL", "media_sink:playback_FL"], capture_output=True, env=env)
        subprocess.run(["pw-link", "gui_sink:monitor_FR", "media_sink:playback_FR"], capture_output=True, env=env)
    except Exception:
        pass







    # Ensure screen width and height are even multiples of 4 for VNC compatibility
    width = (width // 4) * 4
    height = (height // 4) * 4

    # Start TigerVNC Xvnc (native X server + VNC server combined)
    log_vnc = open("/tmp/xvnc.log", "w")
    proc_vnc = subprocess.Popen(
        ["Xvnc", f":{display}", "-geometry", f"{width}x{height}", "-depth", "24", "-rfbport", str(vnc_port), "-SecurityTypes", "None"],
        stdout=log_vnc, stderr=log_vnc, env=env
    )
    xvfb_proc = proc_vnc



    # Give Xvnc a moment to initialize
    await asyncio.sleep(1.0)

    # Check if target application itself is a window manager to avoid conflicts
    import shlex
    cmd_args = shlex.split(app_cmd) if isinstance(app_cmd, str) else app_cmd
    
    is_wm = False
    if cmd_args:
        first_arg = os.path.basename(cmd_args[0]).lower()
        if first_arg in ["awesome", "i3", "openbox", "fluxbox", "twm", "fvwm", "xfwm4"]:
            is_wm = True

    # Start openbox Window Manager with disabled Alt+Scroll desktop switching
    proc_wm = None
    if not is_wm:
        ob_cfg = "/tmp/openbox_no_alt_scroll.xml"
        if not os.path.exists(ob_cfg):
            with open(ob_cfg, "w") as f_ob:
                f_ob.write('<?xml version="1.0" encoding="UTF-8"?><openbox_config xmlns="http://openbox.org/3.4/rc"><desktops><number>1</number><firstdesk>1</firstdesk><popupTime>0</popupTime></desktops><mouse><context name="Root"><mousebind button="A-Up" action="Click"><action name="Focus"/></mousebind><mousebind button="A-Down" action="Click"><action name="Focus"/></mousebind></context><context name="Desktop"><mousebind button="A-Up" action="Click"><action name="Focus"/></mousebind><mousebind button="A-Down" action="Click"><action name="Focus"/></mousebind></context></mouse></openbox_config>')
        log_wm = open("/tmp/openbox.log", "w")
        proc_wm = subprocess.Popen(
            ["openbox", "--config-file", ob_cfg],
            env=env, stdout=log_wm, stderr=log_wm
        )

    # Start target application with per-display log
    proc_app, log_path = _spawn_gui_app(display, app_cmd, env, width, height)


    # Auto-fit window to canvas after launch
    async def _fit_window():
        await asyncio.sleep(1.0)
        try:
            subprocess.run(["xdotool", "search", "--onlyvisible", "--class", "chromium", "windowsize", str(width), str(height)], env=env)
        except Exception:
            pass
    asyncio.create_task(_fit_window())




    ws_port = vnc_port + 2000
    log_ws = open(f"/tmp/websockify_{display}.log", "w")
    ws_cmd = [sys.executable, "-m", "websockify"]
    
    cert_path = "/home/super/.config/unix-hub/tls/cert.pem"
    key_path = "/home/super/.config/unix-hub/tls/key.pem"
    if not (os.path.exists(cert_path) and os.path.exists(key_path)):
        cert_path = "/home/super/.config/audio-bridge/cert.pem"
        key_path = "/home/super/.config/audio-bridge/key.pem"
    if os.path.exists(cert_path) and os.path.exists(key_path):
        ws_cmd.extend(["--cert", cert_path, "--key", key_path])

        
    ws_cmd.extend([str(ws_port), f"127.0.0.1:{vnc_port}"])
    
    proc_ws = subprocess.Popen(
        ws_cmd,
        stdout=log_ws, stderr=log_ws
    )

    cmd_str = app_cmd if isinstance(app_cmd, str) else " ".join(app_cmd)
    _gui_sessions[display] = {
        "proc_xvfb": xvfb_proc,
        "proc_vnc": proc_vnc,
        "proc_wm": proc_wm,
        "proc_app": proc_app,
        "proc_ws": proc_ws,
        "token": token,
        "command": cmd_str,
        "node_id": "local",
        "port": vnc_port,
        "ws_port": ws_port,
        "width": width,
        "height": height,
        "kind": "waypipe" if "waypipe" in cmd_str.lower() else "vnc",
        "is_desktop": is_wm,
        "env": env,
        "log_path": log_path,
        "app_exited": False,
        "exit_code": None,
        "app_exit_time": None,
        "zero_win_since": None,
        "last_active": time.time(),
        "disconnect_time": None
    }

    log.info(f"Started GUI session :{display} on VNC port {vnc_port}, WS port {ws_port} (App: {app_cmd})")
    return {"display": display, "token": token, "port": vnc_port, "ws_port": ws_port}



def stop_gui_session(display: int):
    session = _gui_sessions.pop(display, None)
    if not session:
        return
    log.info(f"Stopping GUI session :{display}")
    
    # Kill all processes spawned under this display
    try:
        subprocess.run(["pkill", "-f", f"vnc_chrome_profile_{display}"], capture_output=True)
        subprocess.run(["pkill", "-f", f"Xvnc :{display}"], capture_output=True)
    except Exception:
        pass

    for proc_key in ["proc_app", "proc_wm", "proc_vnc", "proc_xvfb", "proc_ws"]:
        proc = session.get(proc_key)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try: proc.kill()
                except Exception: pass

    # Clean up temporary Chrome profile directory
    profile_dir = Path(f"/tmp/vnc_chrome_profile_{display}")
    if profile_dir.exists():
        import shutil
        try: shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception: pass



async def gui_session_cleanup_loop():
    while True:
        await asyncio.sleep(10)
        now = time.time()
        to_stop = []
        for display, session in list(_gui_sessions.items()):
            # Poll all subprocesses to reap them if exited (prevents zombie processes)
            for proc_key in ["proc_app", "proc_wm", "proc_vnc", "proc_xvfb"]:
                proc = session.get(proc_key)
                if proc:
                    proc.poll()

            # Clean up session immediately if VNC process exited
            proc_vnc = session.get("proc_vnc")
            if proc_vnc and proc_vnc.returncode is not None:
                log.info(f"GUI session :{display} VNC process exited, cleaning up.")
                to_stop.append(display)
                continue

            # Track exited single-app sessions and reap after 60s warm-relaunch grace
            if not session.get("is_desktop", False):
                proc_app = session.get("proc_app")
                if proc_app and proc_app.returncode is not None:
                    _inspect_gui_session_state(display, session, query_windows=True)
                    exit_time = session.get("app_exit_time")
                    if session.get("app_exited") and exit_time and (now - exit_time > WARM_RELAUNCH_GRACE_SECONDS):
                        log.info(f"GUI session :{display} app exited >{WARM_RELAUNCH_GRACE_SECONDS}s ago, cleaning up warm display.")
                        to_stop.append(display)
                        continue

            # 5 minute disconnect grace period
            disc_time = session.get("disconnect_time")
            if disc_time and (now - disc_time > 300):
                log.info(f"GUI session :{display} disconnected for >5 minutes, cleaning up.")
                to_stop.append(display)
                continue

            # 15 minute inactivity timeout
            last_act = session.get("last_active", now)
            if now - last_act > 900:
                log.info(f"GUI session :{display} idle for >15 minutes, cleaning up.")
                to_stop.append(display)

        for display in to_stop:
            try:
                stop_gui_session(display)
            except Exception as e:
                log.error(f"Error cleaning up GUI session :{display}: {e}")


# ── Web Handlers for VNC/Guacamole ────────────────────────────────────────────

async def handle_gui_start(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        cmd = data.get("command", "").strip()
        width = int(data.get("width", 1024))
        height = int(data.get("height", 768))
        node_id = data.get("node_id", "")

        if not cmd:
            return web.json_response({"status": "error", "message": "Command is required"}, status=400)

        # Map special launcher targets
        if cmd == "desktop":
            cmd = "ghostty" # default shell terminal

        import socket
        local_node = socket.gethostname() + "_workspace"
        ssh_target = node_id.replace("node-", "").replace("node_", "")
        
        if not node_id or node_id == "local" or node_id == local_node or node_id == "tp" or node_id == "node-tp":
            res = await start_gui_session(cmd, width, height)
            return web.json_response({"status": "success", **res})


        else:
            # Proxy request to target node via SSH portal trigger
            try:
                payload = json.dumps({"command": cmd, "width": width, "height": height, "node_id": "local"})
                py_script = f"import urllib.request, ssl; ctx = ssl._create_unverified_context(); req = urllib.request.Request('https://127.0.0.1:8090/api/gui/start', data='{payload}'.encode('utf-8'), headers={{'Content-Type': 'application/json'}}); print(urllib.request.urlopen(req, context=ctx).read().decode('utf-8'))"
                remote_cmd = f"python3 -c {json.dumps(py_script)}"
                proc = await asyncio.create_subprocess_exec("ssh", "-o", "ConnectTimeout=5", ssh_target, remote_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                stdout, stderr = await proc.communicate()
                out_str = stdout.decode('utf-8').strip()
                err_str = stderr.decode('utf-8').strip()
                if proc.returncode == 0 and out_str:
                    res = json.loads(out_str)
                    # Auto-instantiate PulseAudio TCP tunnel sink for target node
                    try:
                        cfg_path = Path.home() / ".config/unix-hub/config.json"
                        if cfg_path.exists():
                            with open(cfg_path, "r") as f:
                                cfg_data = json.load(f)
                                clean_nid = node_id.replace("node-", "").replace("node_", "")
                                ninfo = cfg_data.get("nodes", {}).get(clean_nid, {}) or cfg_data.get("nodes", {}).get(node_id, {})
                                target_ip = ninfo.get("ip")
                                if target_ip:
                                    sink_name = f"{clean_nid}_remote_gui"

                                    # 1. Ensure clean network tunnel sink and direct PipeWire zero-latency links
                                    if not sink_exists(sink_name):
                                        subprocess.run(["pactl", "load-module", "module-tunnel-sink", f"server=tcp:{target_ip}:4713", f"sink_name={sink_name}", f"sink_properties=device.description={clean_nid}_Remote_GUI"], capture_output=True)
                                        # Use direct PipeWire links for zero latency buffer queuing
                                        subprocess.run(["pw-link", f"{sink_name}:monitor_FL", "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Speaker__sink:playback_FL"], capture_output=True)
                                        subprocess.run(["pw-link", f"{sink_name}:monitor_FR", "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Speaker__sink:playback_FR"], capture_output=True)
                                    
                                    # Register audio patchbay link with central coordinator (:8095) matching mod+w menu logic
                                    try:
                                        link_payload = json.dumps({"source_id": f"src_{clean_nid}_gui_sink", "endpoint_id": "end_tp_media_sink", "gain": 1.0}).encode("utf-8")
                                        req = urllib.request.Request(f"{COORDINATOR_URL}/api/link", data=link_payload, headers={"Content-Type": "application/json"}, method="POST")
                                        urllib.request.urlopen(req, timeout=1.0)
                                    except Exception: pass



                                    # 2. Register audio patchbay link with central coordinator (:8095) matching mod+w menu logic
                                    try:
                                        link_payload = json.dumps({"source_id": f"src_{clean_nid}_gui_sink", "endpoint_id": "end_tp_media_sink", "gain": 1.0}).encode("utf-8")
                                        req = urllib.request.Request(f"{COORDINATOR_URL}/api/link", data=link_payload, headers={"Content-Type": "application/json"}, method="POST")
                                        urllib.request.urlopen(req, timeout=1.0)
                                    except Exception: pass






                    except Exception as e_audio:
                        log.warning(f"Auto audio tunnel setup for {node_id} warning: {e_audio}")



                    res["node_id"] = node_id
                    return web.json_response(res)
                else:
                    return web.json_response({"status": "error", "message": f"SSH error on {node_id}: {err_str or 'empty response'}"}, status=500)
            except Exception as ex:
                log.error(f"SSH proxy trigger to {node_id} failed: {ex}")
                return web.json_response({"status": "error", "message": f"SSH proxy trigger failed: {ex}"}, status=500)








    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)



async def handle_gui_resize(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        display = int(data.get("display", 0))
        token = data.get("token", "")
        raw_width = int(data.get("width", 1920))
        raw_height = int(data.get("height", 1080))
        node_id = data.get("node_id", "")
        force = bool(data.get("force", False))

        # Token display resolution lookup fallback
        if display == 0 and token and _gui_sessions:
            for d, sess in _gui_sessions.items():
                if sess.get("token") == token:
                    display = d
                    break

        # Clamp to [320, 3840] x [320, 2160] and round to even integers
        width = (max(320, min(3840, raw_width)) // 2) * 2
        height = (max(320, min(2160, raw_height)) // 2) * 2

        node_key = node_id or "local"
        sess = _gui_sessions.get(display)
        prev_size = None
        if sess and sess.get("width") is not None and sess.get("height") is not None:
            prev_size = (int(sess["width"]), int(sess["height"]))
        elif (node_key, display) in _gui_last_sizes:
            prev_size = _gui_last_sizes[(node_key, display)]

        if not force and prev_size is not None:
            prev_w, prev_h = prev_size
            if abs(width - prev_w) <= 8 and abs(height - prev_h) <= 8:
                return web.json_response({
                    "status": "ok",
                    "display": display,
                    "width": width,
                    "height": height,
                    "skipped": True,
                })

        import socket
        local_node = socket.gethostname() + "_workspace"

        if not node_id or node_id == "local" or node_id == local_node or node_id == "tp" or node_id == "node-tp":
            env = os.environ.copy()
            env["DISPLAY"] = f":{display}"
            try:
                # 1. Try standard xrandr -s
                res = subprocess.run(["xrandr", "-s", f"{width}x{height}"], env=env, capture_output=True)
                if res.returncode != 0:
                    # Fallback: Create new mode dynamically via cvt and xrandr
                    cvt = subprocess.run(["cvt", str(width), str(height), "60"], capture_output=True, text=True)
                    if cvt.stdout and "Modeline" in cvt.stdout:
                        modeline = cvt.stdout.split("Modeline")[1].strip()
                        mode_args = modeline.split()
                        subprocess.run(["xrandr", "--newmode"] + mode_args, env=env, capture_output=True)
                        subprocess.run(["xrandr", "--addmode", "VNC-0", mode_args[0].replace('"', '')], env=env, capture_output=True)
                        subprocess.run(["xrandr", "--output", "VNC-0", "--mode", mode_args[0].replace('"', '')], env=env, capture_output=True)

                # 2. Resize active windows to match new resolution
                subprocess.run(["xdotool", "search", "--onlyvisible", "--class", ".*", "windowsize", str(width), str(height)], env=env, capture_output=True)
                _gui_last_sizes[(node_key, display)] = (width, height)
                if sess is not None:
                    sess["width"] = width
                    sess["height"] = height
                return web.json_response({
                    "status": "ok",
                    "display": display,
                    "width": width,
                    "height": height,
                    "skipped": False,
                })
            except Exception as e_res:
                return web.json_response({"status": "error", "message": str(e_res)}, status=500)
        else:
            ssh_target = node_id.replace("node-", "").replace("node_", "")
            try:
                resize_cmd = f"DISPLAY=:{display} xrandr -s {width}x{height} || true; DISPLAY=:{display} xdotool search --onlyvisible --class '.*' windowsize {width} {height}"
                subprocess.Popen(["ssh", "-o", "ConnectTimeout=3", ssh_target, resize_cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _gui_last_sizes[(node_key, display)] = (width, height)
                if sess is not None:
                    sess["width"] = width
                    sess["height"] = height
                return web.json_response({
                    "status": "ok",
                    "display": display,
                    "width": width,
                    "height": height,
                    "skipped": False,
                })
            except Exception as e:
                log.error(f"Failed to proxy resize to {node_id}: {e}")
                return web.json_response({"status": "error", "message": str(e)}, status=500)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)



async def handle_gui_stop(request: web.Request) -> web.Response:

    try:
        data = await request.json()
        display = int(data.get("display", 0) or 0)
        token = (data.get("token") or "").strip()
        node_id = data.get("node_id", "")
        
        import socket
        local_node = socket.gethostname() + "_workspace"

        if not node_id or node_id == "local" or node_id == local_node or node_id == "tp" or node_id == "node-tp":
            if token:
                for d, sess in list(_gui_sessions.items()):
                    if sess.get("token") == token:
                        stop_gui_session(d)
                        return web.json_response({"status": "success", "display": d})
            if display in _gui_sessions:
                stop_gui_session(display)
                return web.json_response({"status": "success", "display": display})
            elif display == 0 and not token and _gui_sessions:
                for d in list(_gui_sessions.keys()):
                    stop_gui_session(d)
                return web.json_response({"status": "success"})
            return web.json_response({"status": "success", "message": "No session active"})
        else:
            ssh_target = node_id.replace("node-", "").replace("node_", "")
            try:
                stop_cmd = f"pkill -f vnc_chrome_profile && pkill -f Xvnc && pkill -f chromium"
                subprocess.Popen(["ssh", "-o", "ConnectTimeout=3", ssh_target, stop_cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return web.json_response({"status": "success"})
            except Exception as e:
                log.error(f"Failed to proxy stop_vnc to {node_id}: {e}")
                return web.json_response({"status": "error", "message": f"Failed to stop remote GUI session: {e}"}, status=500)


    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_gui_list(request: web.Request) -> web.Response:
    cluster_hop = request.headers.get("X-Cluster-Hop", "0")
    local_only = request.query.get("local_only") == "1" or cluster_hop != "0"
    
    sessions = []
    for display, session in _gui_sessions.items():
        cmd_str = session.get("command", "app")
        kind = session.get("kind") or ("waypipe" if "waypipe" in str(cmd_str).lower() else "vnc")
        state = _inspect_gui_session_state(display, session, query_windows=False)
        item = {
            "display": display,
            "port": session["port"],
            "token": session.get("token", ""),
            "command": cmd_str,
            "node_id": session.get("node_id", "local"),
            "last_active": session["last_active"],
            "kind": kind,
            "is_desktop": state["is_desktop"],
            "app_exited": state["app_exited"],
            "exit_code": state["exit_code"],
            "warm_remaining": state["warm_remaining"],
        }
        if session.get("width") is not None:
            item["width"] = session["width"]
        if session.get("height") is not None:
            item["height"] = session["height"]
        sessions.append(item)
        
    if local_only:
        return web.json_response({"sessions": sessions})
    
    # Query cluster nodes for remote active sessions
    try:
        cfg_path = Path.home() / ".config/unix-hub/config.json"
        if cfg_path.exists():
            with open(cfg_path, "r") as f:
                cfg_data = json.load(f)
                nodes = cfg_data.get("nodes", {})
                for nid, ninfo in nodes.items():
                    if nid in ["local", "tp"]: continue
                    target_ip = ninfo.get("ip")
                    if target_ip:
                        try:
                            # Quick SSH query for remote sessions
                            py_cmd = "import urllib.request, json, ssl; ctx = ssl._create_unverified_context(); req = urllib.request.Request('https://127.0.0.1:8090/api/gui/sessions?local_only=1', headers={'X-Cluster-Hop': '1'}); print(urllib.request.urlopen(req, context=ctx, timeout=1.0).read().decode('utf-8'))"
                            proc = await asyncio.create_subprocess_exec("ssh", "-o", "ConnectTimeout=2", nid, f"python3 -c {json.dumps(py_cmd)}", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                            stdout, _ = await proc.communicate()
                            if proc.returncode == 0 and stdout:
                                r_data = json.loads(stdout.decode('utf-8'))
                                for r_sess in r_data.get("sessions", []):
                                    r_sess["node_id"] = nid
                                    r_sess.setdefault("kind", "waypipe" if "waypipe" in str(r_sess.get("command", "")).lower() else "vnc")
                                    sessions.append(r_sess)
                        except Exception: pass
    except Exception as e:
        log.warning(f"Error gathering remote sessions: {e}")

    return web.json_response({"sessions": sessions})


def _find_gui_session_by_token(token: str):
    if not token:
        return None, None
    for display, session in _gui_sessions.items():
        if session.get("token") == token:
            return display, session
    return None, None


async def handle_gui_windows(request: web.Request) -> web.Response:
    """Return open X11 windows + app-exit/crash/warm-grace state for a GUI session token."""
    token = (request.query.get("token") or "").strip()
    display, session = _find_gui_session_by_token(token)
    if session is None:
        return web.json_response({
            "exists": False,
            "windows": [],
            "app_exited": False,
            "exit_code": None,
            "warm_remaining": 0,
            "is_desktop": False,
            "log_tail": "",
        })

    # If Xvnc died, treat session as ended
    proc_vnc = session.get("proc_vnc")
    if proc_vnc and proc_vnc.poll() is not None:
        stop_gui_session(display)
        return web.json_response({
            "exists": False,
            "windows": [],
            "app_exited": True,
            "exit_code": session.get("exit_code"),
            "warm_remaining": 0,
            "is_desktop": bool(session.get("is_desktop", False)),
            "log_tail": "",
        })

    state = await asyncio.to_thread(_inspect_gui_session_state, display, session, True)
    cmd_str = session.get("command", "app")
    kind = session.get("kind") or ("waypipe" if "waypipe" in str(cmd_str).lower() else "vnc")
    return web.json_response({
        "exists": True,
        "display": display,
        "command": cmd_str,
        "kind": kind,
        "is_desktop": state["is_desktop"],
        "windows": state["windows"],
        "app_exited": state["app_exited"],
        "exit_code": state["exit_code"],
        "warm_remaining": state["warm_remaining"],
        "log_tail": state["log_tail"],
    })


async def handle_gui_relaunch(request: web.Request) -> web.Response:
    """Respawn the same or a new command on an existing warm Xvnc display without dropping VNC."""
    try:
        data = await request.json()
        token = (data.get("token") or "").strip()
        new_cmd = (data.get("command") or "").strip()

        display, session = _find_gui_session_by_token(token)
        if session is None:
            return web.json_response({"status": "expired", "message": "Warm display expired"}, status=404)

        proc_vnc = session.get("proc_vnc")
        if proc_vnc and proc_vnc.poll() is not None:
            stop_gui_session(display)
            return web.json_response({"status": "expired", "message": "VNC display exited"}, status=404)

        cmd_to_run = new_cmd or session.get("command") or "ghostty"
        env = session.get("env") or os.environ.copy()
        env["DISPLAY"] = f":{display}"
        width = int(session.get("width") or 1024)
        height = int(session.get("height") or 768)

        # Terminate any lingering previous app process if still around
        old_proc = session.get("proc_app")
        if old_proc and old_proc.poll() is None:
            try:
                old_proc.terminate()
            except Exception:
                pass

        proc_app, log_path = _spawn_gui_app(display, cmd_to_run, env, width, height)
        session["proc_app"] = proc_app
        session["log_path"] = log_path
        session["command"] = cmd_to_run
        session["app_exited"] = False
        session["exit_code"] = None
        session["app_exit_time"] = None
        session["zero_win_since"] = None
        session["last_active"] = time.time()

        log.info(f"Relaunched '{cmd_to_run}' on warm GUI display :{display}")
        return web.json_response({
            "status": "ok",
            "display": display,
            "token": token,
            "command": cmd_to_run,
        })
    except Exception as e:
        log.error(f"Failed to relaunch GUI app: {e}")
        return web.json_response({"status": "error", "message": str(e)}, status=500)




# ── Waypipe Application Sessions ──────────────────────────────────────────────
_waypipe_sessions: dict[str, dict] = {}

async def handle_waypipe_start(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        node = data.get("node", "local").strip()
        command = data.get("command", "").strip()
        compress = data.get("compress", "lz4").strip()

        if not command:
            return web.json_response({"status": "error", "message": "Command is required"}, status=400)

        session_id = str(uuid.uuid4())[:8]
        patchbay_pipe = str(BASE_DIR / "bin" / "patchbay-waypipe")

        if not os.path.exists(patchbay_pipe):
            patchbay_pipe = "patchbay-waypipe"

        cmd = [patchbay_pipe, node, command, compress]
        log.info(f"Starting Waypipe session {session_id}: {' '.join(cmd)}")

        log_file = open(f"/tmp/waypipe_{session_id}.log", "w")
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=log_file)

        _waypipe_sessions[session_id] = {
            "session_id": session_id,
            "node": node,
            "command": command,
            "compress": compress,
            "proc": proc,
            "start_time": time.time()
        }

        return web.json_response({
            "status": "success",
            "session_id": session_id,
            "node": node,
            "command": command,
            "compress": compress
        })
    except Exception as e:
        log.error(f"Failed to start Waypipe session: {e}")
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_waypipe_stop(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        session_id = data.get("session_id", "").strip()

        session = _waypipe_sessions.pop(session_id, None)
        if not session:
            return web.json_response({"status": "error", "message": "Session not found"}, status=404)

        proc = session.get("proc")
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try: proc.kill()
                except Exception: pass

        return web.json_response({"status": "success", "session_id": session_id})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def handle_waypipe_list(request: web.Request) -> web.Response:
    sessions = []
    for sid, s in list(_waypipe_sessions.items()):
        proc = s.get("proc")
        if proc and proc.poll() is not None:
            # Reaped exited session
            _waypipe_sessions.pop(sid, None)
            continue
        item = {
            "session_id": sid,
            "node": s["node"],
            "command": s["command"],
            "compress": s["compress"],
            "start_time": s["start_time"],
            "kind": "waypipe",
        }
        if s.get("width") is not None:
            item["width"] = s["width"]
        if s.get("height") is not None:
            item["height"] = s["height"]
        sessions.append(item)
    return web.json_response({"sessions": sessions})



_portal_clients: set = set()
_coordinator_ws = None

async def broadcast_to_portal_clients(data: dict):
    if not _portal_clients:
        return
    payload = json.dumps(data)
    disconnected = set()
    for ws in _portal_clients:
        try:
            await ws.send_str(payload)
        except Exception as e:
            log.warning(f"Failed to send theme update to browser portal: {e}")
            disconnected.add(ws)
    for ws in disconnected:
        _portal_clients.discard(ws)

async def broadcast_to_portal_clients_except(data: dict, exclude_ws):
    if not _portal_clients:
        return
    payload = json.dumps(data)
    disconnected = set()
    for ws in _portal_clients:
        if ws is exclude_ws:
            continue
        try:
            await ws.send_str(payload)
        except Exception as e:
            log.warning(f"Failed to send theme update to browser portal: {e}")
            disconnected.add(ws)
    for ws in disconnected:
        _portal_clients.discard(ws)

async def handle_portal_websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    
    _portal_clients.add(ws)
    log.info(f"Browser portal client connected. Active: {len(_portal_clients)}")
    
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    payload = json.loads(msg.data)
                    event = payload.get("event")
                    if event == "theme_updated":
                        theme_name = payload.get("theme")
                        log.info(f"Received theme_updated from portal client: {theme_name}")
                        # Forward to the coordinator if connection is alive
                        if _coordinator_ws is not None and not _coordinator_ws.closed:
                            await _coordinator_ws.send_json({
                                "event": "theme_updated",
                                "theme": theme_name
                            })
                        # Also broadcast to other connected portal clients locally
                        await broadcast_to_portal_clients_except(payload, exclude_ws=ws)
                except Exception as e:
                    log.warning(f"Error handling message from portal client: {e}")
            elif msg.type == web.WSMsgType.ERROR:
                log.warning(f"Portal client websocket closed with error: {ws.exception()}")
    finally:
        _portal_clients.discard(ws)
        log.info(f"Browser portal client disconnected. Active: {len(_portal_clients)}")
        
    return ws

import sqlite3

async def agent_telemetry_loop():
    while True:
        try:
            if not _portal_clients:
                await asyncio.sleep(1.5)
                continue
                
            python_script = """import sqlite3, json, os
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps([]))
    exit(0)
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
try:
    cur.execute("ALTER TABLE agents ADD COLUMN harness TEXT DEFAULT NULL")
    conn.commit()
except sqlite3.OperationalError:
    pass
cur.execute('''
    SELECT a.id, a.name, a.role, a.status, a.socket_name, a.pane_id, a.session_name, a.window_name,
           COALESCE(a.harness, 'unknown') as harness,
           COALESCE(a.loop_mode, 'supervised') as loop_mode,
           COALESCE(l.last_phase, 'idle') as phase
    FROM agents a
    LEFT JOIN loop_state l ON a.id = l.agent_id
    WHERE a.status != 'dead'
    ORDER BY a.updated_at DESC
''')
agents = [dict(r) for r in cur.fetchall()]
if agents:
    agent_ids = [ag['id'] for ag in agents]
    placeholders = ','.join('?' for _ in agent_ids)
    cur.execute(f'''
        SELECT agent_id, event_type as action, payload_json, timestamp as created_at
        FROM (
            SELECT agent_id, event_type, payload_json, timestamp,
                   ROW_NUMBER() OVER (PARTITION BY agent_id ORDER BY timestamp DESC) as rn
            FROM oversight_events
            WHERE agent_id IN ({placeholders})
        )
        WHERE rn <= 3
    ''', agent_ids)
    events = cur.fetchall()
    events_by_agent = {}
    for e in events:
        row = dict(e)
        try:
            payload = json.loads(row.get('payload_json') or '{{}}')
        except Exception:
            payload = {}
        row['command'] = payload.get('command') or payload.get('event') or payload.get('name') or ''
        row['result'] = payload.get('result') or payload.get('commit_hash') or payload.get('exit_code') or ''
        
        aid = row['agent_id']
        if aid not in events_by_agent:
            events_by_agent[aid] = []
        events_by_agent[aid].append(row)
    for ag in agents:
        ag['recent_logs'] = events_by_agent.get(ag['id'], [])
else:
    for ag in agents:
        ag['recent_logs'] = []
print(json.dumps(agents))
"""
            nodes_to_poll = ["local", "bl", "zb", "tp"]
            try:
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                        if resp.status == 200:
                            state = await resp.json()
                            for nid in state.get("nodes", {}).keys():
                                if nid not in nodes_to_poll:
                                    nodes_to_poll.append(nid)
            except Exception:
                pass
            tasks = []
            for node in nodes_to_poll:
                tasks.append(run_node_cmd(node, ["python3"], stdin_data=python_script))
                
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            all_agents = []
            for node, res in zip(nodes_to_poll, results):
                if isinstance(res, Exception):
                    continue
                code, stdout, stderr = res
                if code == 0:
                    try:
                        agents = json.loads(stdout)
                        for ag in agents:
                            ag["node_id"] = node
                        all_agents.extend(agents)
                    except Exception as e:
                        log.warning(f"Failed to parse agents from {node}: {e}")
            
            log.info(f"Broadcasting agents update: {all_agents}")
            await broadcast_to_portal_clients({
                "event": "agents_update",
                "data": all_agents
            })
        except Exception as e:
            log.warning(f"agent_telemetry_loop error: {e}")
            
        await asyncio.sleep(3.0)

async def uptime_telemetry_loop():
    while True:
        try:
            if not _portal_clients:
                await asyncio.sleep(2.0)
                continue
                
            python_script = """import os, json, subprocess
def get_uptime():
    try:
        with open('/proc/uptime', 'r') as f: return float(f.readline().split()[0])
    except: return 0.0
def get_load():
    try:
        with open('/proc/loadavg', 'r') as f: 
            p = f.readline().split()
            return [float(p[0]), float(p[1]), float(p[2])]
    except: return [0.0, 0.0, 0.0]
def get_mem():
    try:
        with open('/proc/meminfo', 'r') as f:
            lines = f.readlines()
            mem_total = 0
            mem_free = 0
            for line in lines:
                if line.startswith('MemTotal:'): mem_total = int(line.split()[1])
                elif line.startswith('MemAvailable:'): mem_free = int(line.split()[1])
            return mem_total, mem_free
    except: return 0, 0
def check_process(name):
    try:
        output = subprocess.check_output(["pgrep", "-f", name])
        return len(output.strip()) > 0
    except subprocess.CalledProcessError:
        return False

services = {
    "tmux": check_process("tmux server"),
    "unixhub": check_process("webrtc_portal.py"),
    "audio": check_process("pipewire") or check_process("pulseaudio")
}

data = {
    "uptime": get_uptime(),
    "load": get_load(),
    "mem_total": get_mem()[0],
    "mem_free": get_mem()[1],
    "services": services
}
print(json.dumps(data))
"""
            nodes_to_poll = ["local", "bl", "zb", "tp"]
            try:
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                        if resp.status == 200:
                            state = await resp.json()
                            for nid in state.get("nodes", {}).keys():
                                if nid not in nodes_to_poll:
                                    nodes_to_poll.append(nid)
            except Exception:
                pass
            tasks = []
            for node in nodes_to_poll:
                tasks.append(run_node_cmd(node, ["python3"], stdin_data=python_script))
                
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            cluster_health = []
            for node, res in zip(nodes_to_poll, results):
                if isinstance(res, Exception):
                    cluster_health.append({"node_id": node, "status": "offline", "error": str(res)})
                    continue
                code, stdout, stderr = res
                if code == 0:
                    try:
                        data = json.loads(stdout)
                        data["node_id"] = node
                        data["status"] = "online"
                        cluster_health.append(data)
                    except Exception as e:
                        cluster_health.append({"node_id": node, "status": "offline", "error": f"Parse error: {e}"})
                else:
                    cluster_health.append({"node_id": node, "status": "offline", "error": f"Exit code {code}"})
            
            await broadcast_to_portal_clients({
                "event": "uptime_update",
                "data": cluster_health
            })
        except Exception as e:
            log.warning(f"uptime_telemetry_loop error: {e}")
            
        await asyncio.sleep(5.0)

async def handle_agent_spawn(request: web.Request) -> web.Response:
    node_id = request.query.get("node", "local")
    try:
        data = await request.json()
    except Exception:
        data = {}
        
    name = data.get("name", "NoteAgent")
    role = data.get("role", "BUILDER")
    harness = data.get("harness", "Note Knowledge Base")
    instructions = data.get("instructions", "")
    source_note = data.get("source_note", "AGENTS.md")
    
    python_script = f"""import sqlite3, json, os, uuid, subprocess
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(os.path.dirname(db_path)):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

conn = sqlite3.connect(db_path)
cur = conn.cursor()

agent_id = "agent-" + str(uuid.uuid4())[:8]
session_name = "note-" + str(uuid.uuid4())[:6]
window_name = "main"

# Create persistent tmux session
cmd = ["tmux", "-L", "default", "new-session", "-d", "-s", session_name, "-n", window_name, "bash"]
subprocess.run(cmd, capture_output=True)

# Resolve pane_id
pane_proc = subprocess.run(["tmux", "-L", "default", "list-panes", "-t", session_name, "-F", "#{{pane_id}}"], capture_output=True, text=True)
pane_id = pane_proc.stdout.strip().split("\\n")[0] if pane_proc.stdout.strip() else "%0"

# Register in agents table
cur.execute('''
    INSERT OR REPLACE INTO agents (id, name, role, status, socket_name, pane_id, session_name, window_name, harness, loop_mode, updated_at)
    VALUES (?, ?, ?, 'running', 'default', ?, ?, ?, ?, 'supervised', CURRENT_TIMESTAMP)
''', (agent_id, {json.dumps(name)}, {json.dumps(role)}, pane_id, session_name, window_name, {json.dumps(harness)}))

cur.execute('''
    CREATE TABLE IF NOT EXISTS oversight_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_id TEXT,
        event_type TEXT,
        payload_json TEXT,
        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
    )
''')

cur.execute('''
    INSERT INTO oversight_events (agent_id, event_type, payload_json, timestamp)
    VALUES (?, 'spawn', ?, CURRENT_TIMESTAMP)
''', (agent_id, {json.dumps(json.dumps({"source_note": source_note, "snippet": instructions[:200]}))}))

conn.commit()
conn.close()

# If instructions provided, send to tmux pane
if {json.dumps(instructions)}:
    prompt = "echo " + {json.dumps("--- Spawned from Note: " + source_note + " ---")}
    subprocess.run(["tmux", "-L", "default", "send-keys", "-t", pane_id, prompt, "ENTER"], capture_output=True)

print(json.dumps({{"status": "ok", "agent_id": agent_id, "session": session_name, "pane": pane_id}}))
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        try:
            res = json.loads(stdout)
            return web.json_response(res)
        except Exception:
            return web.json_response({"status": "ok", "output": stdout})
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)

async def handle_agent_pause(request: web.Request) -> web.Response:
    agent_id = request.match_info.get("agent_id")
    node_id = request.query.get("node", "local")
    if not agent_id:
        return web.json_response({"error": "Missing agent_id"}, status=400)
        
    python_script = f"""import sqlite3, json, os
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps({{"error": "agents.db not found"}}))
    exit(1)
conn = sqlite3.connect(db_path)
conn.execute("UPDATE loop_state SET paused = 1 WHERE agent_id = ?", ("{agent_id}",))
conn.execute("UPDATE agents SET status = 'paused' WHERE id = ?", ("{agent_id}",))
conn.commit()
conn.close()
print(json.dumps({{"status": "success"}}))
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        return web.json_response({"status": "success"})
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)

async def handle_agent_kill(request: web.Request) -> web.Response:
    agent_id = request.match_info.get("agent_id")
    node_id = request.query.get("node", "local")
    if not agent_id:
        return web.json_response({"error": "Missing agent_id"}, status=400)
        
    python_script = f"""import sqlite3, json, os, subprocess
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps({{"error": "agents.db not found"}}))
    exit(1)
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
cur.execute("SELECT socket_name, session_name, pane_id FROM agents WHERE id = ?", ("{agent_id}",))
row = cur.fetchone()
conn.close()
if row and row['pane_id']:
    socket_name = row['socket_name'] or "default"
    pane_id = row['pane_id']
    subprocess.run(["tmux", "-L", socket_name, "kill-pane", "-t", pane_id], capture_output=True)
    print(json.dumps({{"status": "success", "killed": True}}))
else:
    print(json.dumps({{"error": "Agent location not found"}}))
    exit(1)
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        return web.json_response({"status": "success", "killed": True})
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)


async def handle_agent_send_input(request: web.Request) -> web.Response:
    agent_id = request.match_info.get("agent_id")
    node_id = request.query.get("node", "local")
    if not agent_id:
        return web.json_response({"error": "Missing agent_id"}, status=400)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    
    message = data.get("message")
    if message is None:
        return web.json_response({"error": "Missing message"}, status=400)
        
    python_script = f"""import sqlite3, json, os, subprocess
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps({{"error": "agents.db not found"}}))
    exit(1)
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
cur.execute("SELECT socket_name, session_name, pane_id FROM agents WHERE id = ?", ("{agent_id}",))
row = cur.fetchone()
conn.close()
if row and row['pane_id']:
    socket_name = row['socket_name'] or "default"
    pane_id = row['pane_id']
    msg = {json.dumps(message)}
    if msg in ("C-c", "C-d"):
        r = subprocess.run(["tmux", "-L", socket_name, "send-keys", "-t", pane_id, msg], capture_output=True)
    else:
        r = subprocess.run(["tmux", "-L", socket_name, "send-keys", "-t", pane_id, msg, "ENTER"], capture_output=True)
    
    if r.returncode == 0:
        print(json.dumps({{"status": "success"}}))
    else:
        print(json.dumps({{"error": r.stderr.decode().strip()}}))
else:
    print(json.dumps({{"error": "Agent pane not found"}}))
    exit(1)
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        try:
            res = json.loads(stdout)
            if "error" in res:
                return web.json_response({"error": res["error"]}, status=500)
            return web.json_response(res)
        except Exception as e:
            return web.json_response({"error": f"Failed to parse script output: {stdout}"}, status=500)
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)





async def handle_list_agents(request: web.Request) -> web.Response:
    python_script = """import sqlite3, json, os
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps([]))
    exit(0)
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
try:
    cur.execute("ALTER TABLE agents ADD COLUMN harness TEXT DEFAULT NULL")
    conn.commit()
except sqlite3.OperationalError:
    pass
cur.execute('''
    SELECT a.id, a.name, a.role, a.status, a.socket_name, a.pane_id, a.session_name, a.window_name,
           COALESCE(a.harness, 'unknown') as harness,
           COALESCE(a.loop_mode, 'supervised') as loop_mode,
           COALESCE(l.last_phase, 'idle') as phase
    FROM agents a
    LEFT JOIN loop_state l ON a.id = l.agent_id
    WHERE a.status != 'dead'
    ORDER BY a.updated_at DESC
''')
agents = [dict(r) for r in cur.fetchall()]
if agents:
    agent_ids = [ag['id'] for ag in agents]
    placeholders = ','.join('?' for _ in agent_ids)
    cur.execute(f'''
        SELECT agent_id, event_type as action, payload_json, timestamp as created_at
        FROM (
            SELECT agent_id, event_type, payload_json, timestamp,
                   ROW_NUMBER() OVER (PARTITION BY agent_id ORDER BY timestamp DESC) as rn
            FROM oversight_events
            WHERE agent_id IN ({placeholders})
        )
        WHERE rn <= 3
    ''', agent_ids)
    events = cur.fetchall()
    events_by_agent = {}
    for e in events:
        row = dict(e)
        try:
            payload = json.loads(row.get('payload_json') or '{{}}')
        except Exception:
            payload = {}
        row['command'] = payload.get('command') or payload.get('event') or payload.get('name') or ''
        row['result'] = payload.get('result') or payload.get('commit_hash') or payload.get('exit_code') or ''
        
        aid = row['agent_id']
        if aid not in events_by_agent:
            events_by_agent[aid] = []
        events_by_agent[aid].append(row)
    for ag in agents:
        ag['recent_logs'] = events_by_agent.get(ag['id'], [])
else:
    for ag in agents:
        ag['recent_logs'] = []
print(json.dumps(agents))
"""
    nodes_to_poll = ["local", "bl", "zb", "tp"]
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    state = await resp.json()
                    for nid in state.get("nodes", {}).keys():
                        if nid not in nodes_to_poll:
                            nodes_to_poll.append(nid)
    except Exception:
        pass
    tasks = []
    for node in nodes_to_poll:
        tasks.append(run_node_cmd(node, ["python3"], stdin_data=python_script))
        
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    all_agents = []
    for node, res in zip(nodes_to_poll, results):
        if isinstance(res, Exception):
            continue
        code, stdout, stderr = res
        if code == 0:
            try:
                agents = json.loads(stdout)
                for ag in agents:
                    ag["node_id"] = node
                all_agents.extend(agents)
            except Exception as e:
                log.warning(f"Failed to parse agents from {node}: {e}")
                
    return web.json_response({"agents": all_agents})


async def handle_agent_resume(request: web.Request) -> web.Response:
    agent_id = request.match_info.get("agent_id")
    node_id = request.query.get("node", "local")
    if not agent_id:
        return web.json_response({"error": "Missing agent_id"}, status=400)
        
    python_script = f"""import sqlite3, json, os
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps({{"error": "agents.db not found"}}))
    exit(1)
conn = sqlite3.connect(db_path)
conn.execute("UPDATE loop_state SET paused = 0, updated_at = CURRENT_TIMESTAMP WHERE agent_id = ?", ("{agent_id}",))
conn.execute("UPDATE agents SET status = 'running', updated_at = CURRENT_TIMESTAMP WHERE id = ?", ("{agent_id}",))
conn.commit()
conn.close()
print(json.dumps({{"status": "success"}}))
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        return web.json_response({"status": "success"})
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)


async def handle_agent_loop_mode(request: web.Request) -> web.Response:
    agent_id = request.match_info.get("agent_id")
    node_id = request.query.get("node", "local")
    if not agent_id:
        return web.json_response({"error": "Missing agent_id"}, status=400)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    
    loop_mode = data.get("loop_mode")
    if not loop_mode:
        return web.json_response({"error": "Missing loop_mode"}, status=400)
        
    python_script = f"""import sqlite3, json, os, subprocess
db_path = os.path.expanduser("~/.local/share/lazy-terminal/agents.db")
if not os.path.exists(db_path):
    print(json.dumps({{"error": "agents.db not found"}}))
    exit(1)
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
cur.execute("SELECT socket_name, pane_id FROM agents WHERE id = ?", ("{agent_id}",))
row = cur.fetchone()
if not row:
    print(json.dumps({{"error": "Agent not found"}}))
    exit(1)
socket_name = row['socket_name'] or "default"
pane_id = row['pane_id']

conn.execute("UPDATE agents SET loop_mode = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", ("{loop_mode}", "{agent_id}"))
conn.commit()
conn.close()

if pane_id:
    # Also set tmux pane option @agent_loop_mode
    subprocess.run(["tmux", "-L", socket_name, "set-option", "-p", "-t", pane_id, "@agent_loop_mode", "{loop_mode}"], capture_output=True)

print(json.dumps({{"status": "success"}}))
"""
    code, stdout, stderr = await run_node_cmd(node_id, ["python3"], stdin_data=python_script)
    if code == 0:
        return web.json_response({"status": "success"})
    else:
        return web.json_response({"error": f"Failed on node {node_id}: {stderr}"}, status=500)


async def coordinator_sync_loop():
    global _coordinator_ws
    import aiohttp
    import asyncio
    
    while True:
        try:
            ws_url = COORDINATOR_URL.replace("http://", "ws://").replace("https://", "wss://") + "/ws/control"
            if PATCHBAY_SECRET:
                ws_url += f"?token={PATCHBAY_SECRET}"
            log.info(f"Connecting to coordinator theme sync at {ws_url}...")
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(ws_url) as ws:
                    _coordinator_ws = ws
                    log.info("Connected to coordinator theme sync WebSocket.")
                    
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                payload = json.loads(msg.data)
                                event = payload.get("event")
                                if event == "theme_updated":
                                    theme_name = payload.get("theme")
                                    log.info(f"Received theme_updated event from coordinator: {theme_name}")
                                    # Broadcast to all connected browser portals
                                    await broadcast_to_portal_clients({
                                        "event": "theme_updated",
                                        "theme": theme_name
                                    })
                            except Exception as e:
                                log.warning(f"Error parsing message in coordinator_sync_loop: {e}")
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
        except asyncio.CancelledError:
            log.info("coordinator_sync_loop cancelled.")
            break
        except Exception as e:
            log.warning(f"coordinator_sync_loop disconnected/failed: {e}. Reconnecting in 5 seconds...")
        finally:
            _coordinator_ws = None
        await asyncio.sleep(5)


# Guacamole protocol parser helper functions
def parse_instruction(data: str) -> tuple[list[str], str]:
    elements = []
    idx = 0
    while idx < len(data):
        dot = data.find(".", idx)
        if dot == -1:
            break
        try:
            length = int(data[idx:dot])
        except ValueError:
            break
        val_start = dot + 1
        val_end = val_start + length
        if val_end > len(data):
            break
        val = data[val_start:val_end]
        elements.append(val)
        
        if val_end >= len(data):
            break
        sep = data[val_end]
        idx = val_end + 1
        if sep == ";":
            return elements, data[idx:]
    return [], data


def make_instruction(op: str, *args) -> str:
    parts = [f"{len(op)}.{op}"]
    for arg in args:
        parts.append(f"{len(str(arg))}.{arg}")
    return ",".join(parts) + ";"





async def resolve_vnc_token(token: str) -> tuple[str, int, str]:
    """
    Resolves the VNC token to a target IP, VNC port, and password.
    First checks local _gui_sessions, then queries the coordinator (port 8095).
    """
    # Check local sessions first
    for display, session in _gui_sessions.items():
        if session.get("token") == token:
            return "127.0.0.1", session.get("port"), session.get("password", "")

    # Query the central coordinator
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=2.0) as resp:
                if resp.status == 200:
                    state = await resp.json()
                    displays = state.get("displays", {})
                    nodes = state.get("nodes", {})
                    if isinstance(displays, dict):
                        for disp in displays.values():
                            if disp.get("token") == token:
                                node_id = disp.get("node_id")
                                port = disp.get("port")
                                password = disp.get("password", "")
                                node = nodes.get(node_id)
                                if node and port:
                                    return node.get("ip"), int(port), password
                    for node_id, node in nodes.items():
                        node_displays = node.get("displays", [])
                        if isinstance(node_displays, list):
                            for disp in node_displays:
                                if disp.get("token") == token:
                                    port = disp.get("port")
                                    password = disp.get("password", "")
                                    return node.get("ip"), int(port), password
                        elif isinstance(node_displays, dict):
                            for disp in node_displays.values():
                                if disp.get("token") == token:
                                    port = disp.get("port")
                                    password = disp.get("password", "")
                                    return node.get("ip"), int(port), password
    except Exception as e:
        log.warning(f"Coordinator token query failed: {e}")

    # Fallback to SSH hostname / Tailscale IP mapping resolution
    try:
        cfg_path = Path.home() / ".config/unix-hub/config.json"
        if cfg_path.exists():
            with open(cfg_path, "r") as f:
                cfg_data = json.load(f)
                nodes_cfg = cfg_data.get("nodes", {})
                for nid, ninfo in nodes_cfg.items():
                    target_ip = ninfo.get("ip") or ninfo.get("tailscale_ip")
                    if target_ip:
                        for proto in ["https", "http"]:
                            try:
                                import aiohttp, ssl
                                ctx = ssl._create_unverified_context()
                                async with aiohttp.ClientSession() as session:
                                    async with session.get(f"{proto}://{target_ip}:8090/api/gui/sessions?local_only=1", ssl=ctx if proto=="https" else None, timeout=1.5) as resp:
                                        if resp.status == 200:
                                            sess_data = await resp.json()
                                            sessions = sess_data.get("sessions", [])
                                            sess_iterable = sessions.values() if isinstance(sessions, dict) else sessions
                                            for sinfo in sess_iterable:
                                                if isinstance(sinfo, dict) and sinfo.get("token") == token:
                                                    return target_ip, int(sinfo.get("port")), sinfo.get("password", "")
                            except Exception: pass

    except Exception as e:
        log.error(f"Fallback resolve_vnc_token error: {e}")

    # Final SSH direct query fallback for node hostnames (node-bl, node-zb, etc.)
    for host in ["node-bl", "node-zb", "node-tp", "bl", "zb", "tp"]:
        try:
            py_code = f"import urllib.request, ssl, json; ctx = ssl._create_unverified_context(); req = urllib.request.Request('https://127.0.0.1:8090/api/gui/sessions?local_only=1'); res = json.loads(urllib.request.urlopen(req, context=ctx).read().decode('utf-8')); print(json.dumps(res))"
            proc = await asyncio.create_subprocess_exec("ssh", "-o", "ConnectTimeout=2", host, f"python3 -c {json.dumps(py_code)}", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode == 0 and stdout:
                sess_data = json.loads(stdout.decode('utf-8'))
                sessions = sess_data.get("sessions", [])
                sess_iterable = sessions.values() if isinstance(sessions, dict) else sessions
                for sinfo in sess_iterable:
                    if isinstance(sinfo, dict) and sinfo.get("token") == token:
                        return host, int(sinfo.get("port")), sinfo.get("password", "")
        except Exception: pass

    return None, None, None




async def handle_guacamole_tunnel(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(protocols=("binary", "base64", "guacamole"))
    await ws.prepare(request)

    token = request.query.get("token")
    log.info(f"VNC WebSocket proxy tunnel request: token={token}")

    # Resolve token to target node VNC IP and Port
    target_ip, target_port, target_password = await resolve_vnc_token(token)

    if not target_ip or not target_port:
        log.warning(f"VNC WebSocket connection rejected: invalid token {token}")
        await ws.close(code=4003, message="Invalid token")
        return ws

    target_session = None
    for display, session in _gui_sessions.items():
        if session["token"] == token:
            target_session = session
            break

    if target_session:
        target_session["disconnect_time"] = None
        target_session["last_active"] = time.time()

    reader = None
    writer = None

    try:
        log.info(f"Connecting native WebSocket proxy to VNC server at {target_ip}:{target_port}...")
        reader, writer = await asyncio.open_connection(target_ip, target_port)
    except Exception as e:
        log.error(f"Failed to connect to VNC server at {target_ip}:{target_port}: {e}")
        await ws.close(code=4004, message="VNC server unreachable")
        return ws

    async def vnc_to_ws():
        try:
            while not ws.closed:
                data = await reader.read(16384)
                if not data:
                    break
                if target_session:
                    target_session["last_active"] = time.time()
                await ws.send_bytes(data)
        except Exception as e:
            log.debug(f"vnc_to_ws ended: {e}")

    async def ws_to_vnc():
        try:
            async for msg in ws:
                if target_session:
                    target_session["last_active"] = time.time()
                if msg.type == WSMsgType.BINARY:
                    writer.write(msg.data)
                    await writer.drain()
                elif msg.type == WSMsgType.TEXT:
                    writer.write(msg.data.encode("utf-8"))
                    await writer.drain()
        except Exception as e:
            log.debug(f"ws_to_vnc ended: {e}")

    read_task = asyncio.create_task(vnc_to_ws())
    write_task = asyncio.create_task(ws_to_vnc())

    try:
        await asyncio.gather(read_task, write_task)
    finally:
        read_task.cancel()
        write_task.cancel()
        writer.close()
        if target_session:
            target_session["disconnect_time"] = time.time()

    return ws
# ── Monitor dashboard ─────────────────────────────────────────────────────────


async def handle_api_status(request: web.Request) -> web.Response:
    """Polling endpoint for the monitor dashboard — returns full system state."""
    import numpy as np

    # Sink states from pactl
    sink_lines = pactl("list", "short", "sinks").splitlines()
    sink_states = {}
    for line in sink_lines:
        parts = line.split()
        if len(parts) >= 5:
            sink_states[parts[1]] = parts[4]   # e.g. RUNNING / SUSPENDED

    # RMS level per sink — quick 100ms pacat read
    levels = {}
    for sink_name in sink_states:
        try:
            env = {**os.environ, "PULSE_SERVER": PULSE_SERVER}
            proc = await asyncio.create_subprocess_exec(
                "pacat", "--record",
                f"--device={sink_name}.monitor",
                "--format=float32le", "--rate=16000", "--channels=1",
                "--latency-msec=50",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                raw = await asyncio.wait_for(proc.stdout.read(3200), timeout=0.18)
            except asyncio.TimeoutError:
                raw = b""
            proc.terminate()
            if raw and len(raw) >= 4:
                chunk = np.frombuffer(raw, dtype=np.float32)
                rms = float(np.sqrt(np.mean(chunk ** 2)))
            else:
                rms = 0.0
            levels[sink_name] = round(min(rms * 5.0, 1.0), 4)  # 0..1 normalised
        except Exception:
            levels[sink_name] = 0.0

    # Voice daemon
    v_status = Path("/tmp/voice_daemon_status").read_text().strip() \
        if Path("/tmp/voice_daemon_status").exists() else "offline"
    v_last   = Path("/tmp/voice_daemon_last").read_text().strip() \
        if Path("/tmp/voice_daemon_last").exists() else ""
    v_pid    = Path("/tmp/voice_daemon.pid").read_text().strip() \
        if Path("/tmp/voice_daemon.pid").exists() else ""

    # Active peers
    peers = [
        {"peer_id": pid, "sink": p["sink"],
         "level": levels.get(p["sink"], 0.0)}
        for pid, p in _peers.items()
    ]

    return web.json_response({
        "sinks":        [{
            "name":  s,
            "state": sink_states.get(s, "UNKNOWN"),
            "level": levels.get(s, 0.0),
            "peers": [p["peer_id"] for p in peers if p["sink"] == s],
        } for s in sink_states if s.startswith(("voice_", "memo_", "media_", "obs_"))],
        "peers":        peers,
        "voice": {
            "status": v_status,
            "last":   v_last,
            "pid":    v_pid,
        },
        "ts": __import__("time").time(),
    })


MONITOR_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>unix-hub Monitor</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>📡</text></svg>">
<style>
:root {
  --bg:#0a0a12; --surface:#13131e; --surface2:#1a1a28;
  --border:#252538; --accent:#7c6af7; --accent2:#a78bfa;
  --green:#22c55e; --yellow:#eab308; --red:#ef4444;
  --text:#e2e8f0; --muted:#64748b; --dim:#94a3b8;
}
* { box-sizing:border-box; margin:0; padding:0; }
body {
  background:var(--bg); color:var(--text);
  font-family:'Inter',system-ui,sans-serif;
  min-height:100vh; padding:1.5rem;
}
h1 { font-size:1.4rem; color:var(--accent); margin-bottom:0.25rem; }
.subtitle { color:var(--muted); font-size:0.82rem; margin-bottom:1.5rem; }
.grid {
  display:grid;
  grid-template-columns:repeat(auto-fill, minmax(260px, 1fr));
  gap:1rem; margin-bottom:1.5rem;
}
.card {
  background:var(--surface); border:1px solid var(--border);
  border-radius:14px; padding:1.2rem;
  transition:border-color 0.3s;
}
.card.active { border-color:var(--green); }
.card.active .sink-name { color:var(--green); }
.card h3 { font-size:0.8rem; color:var(--muted); margin-bottom:0.5rem;
  text-transform:uppercase; letter-spacing:0.06em; }
.sink-name { font-size:1rem; font-weight:600; margin-bottom:0.75rem; }
.level-track {
  height:8px; background:var(--surface2); border-radius:4px;
  overflow:hidden; margin-bottom:0.6rem;
}
.level-bar {
  height:100%; width:0%; border-radius:4px;
  background:linear-gradient(90deg, var(--green), var(--accent));
  transition:width 0.08s ease-out;
}
.state-badge {
  display:inline-block; font-size:0.72rem; padding:0.15rem 0.5rem;
  border-radius:999px; font-weight:600;
  background:var(--surface2); color:var(--muted);
}
.state-badge.running { background:#14532d; color:var(--green); }
.peers-tag {
  margin-top:0.5rem; font-size:0.78rem; color:var(--dim);
}
/* Voice panel */
#voice-panel {
  background:var(--surface); border:1px solid var(--border);
  border-radius:14px; padding:1.2rem; margin-bottom:1.5rem;
  display:flex; align-items:flex-start; gap:1.2rem; flex-wrap:wrap;
}
.voice-status { display:flex; align-items:center; gap:0.5rem; }
.pulse-dot {
  width:10px; height:10px; border-radius:50%;
  background:var(--muted); flex-shrink:0;
}
.pulse-dot.listening { background:var(--green);
  animation:pulse 1.5s ease-in-out infinite; }
.pulse-dot.processing { background:var(--yellow);
  animation:pulse 0.4s ease-in-out infinite; }
.pulse-dot.muted { background:var(--red); }
@keyframes pulse {
  0%,100% { box-shadow:0 0 0 0 currentColor; }
  50% { box-shadow:0 0 0 5px transparent; }
}
#transcript-box {
  flex:1; min-width:200px;
  background:var(--surface2); border-radius:10px; padding:0.75rem;
  font-size:0.88rem; min-height:48px;
  border:1px solid var(--border);
}
#transcript-box .new { color:var(--text); }
#transcript-box .old { color:var(--muted); }
/* Peers list */
#peers-panel {
  background:var(--surface); border:1px solid var(--border);
  border-radius:14px; padding:1.2rem;
}
#peers-panel h2 { font-size:0.9rem; color:var(--accent);
  margin-bottom:0.75rem; }
.peer-row {
  display:flex; align-items:center; justify-content:space-between;
  padding:0.4rem 0; border-bottom:1px solid var(--border);
  font-size:0.85rem;
}
.peer-row:last-child { border:none; }
.peer-id { font-family:monospace; color:var(--accent2); }
.peer-sink { color:var(--dim); }
peer-level { width:60px; }
.empty { color:var(--muted); font-size:0.85rem; }
.dot { display:inline-block; width:7px; height:7px;
  border-radius:50%; margin-right:5px; background:var(--muted); }
.dot.on { background:var(--green); }
</style>
</head>
<body>
<h1>📡 unix-hub Monitor</h1>
<p class="subtitle">Receiving end — live sink levels and voice stream</p>

<div id="voice-panel">
  <div class="voice-status">
    <div class="pulse-dot" id="vpulse"></div>
    <div>
      <div style="font-size:0.75rem;color:var(--muted);margin-bottom:2px">VOICE DAEMON</div>
      <div id="vstatus" style="font-weight:600">—</div>
    </div>
  </div>
  <div id="transcript-box">
    <span style="color:var(--muted);font-size:0.82rem">Waiting for speech…</span>
  </div>
</div>

<div class="grid" id="sinks-grid"></div>

<div id="peers-panel">
  <h2>🔗 Active WebRTC Peers</h2>
  <div id="peers-body"><span class="empty">No peers connected</span></div>
</div>

<script>
const API = window.location.origin + '/api/status';
let lastTranscript = '';
let history = [];

function levelColor(lvl) {
  if (lvl > 0.6) return '#ef4444';
  if (lvl > 0.2) return '#eab308';
  return 'var(--green)';
}

function renderSinks(sinks) {
  const grid = document.getElementById('sinks-grid');
  sinks.forEach(sink => {
    let card = document.getElementById('sink-' + sink.name);
    if (!card) {
      card = document.createElement('div');
      card.className = 'card';
      card.id = 'sink-' + sink.name;
      card.innerHTML = `
        <h3>Virtual Sink</h3>
        <div class="sink-name">${sink.name}</div>
        <div class="level-track"><div class="level-bar" id="bar-${sink.name}"></div></div>
        <span class="state-badge" id="badge-${sink.name}">${sink.state}</span>
        <div class="peers-tag" id="ptag-${sink.name}"></div>`;
      grid.appendChild(card);
    }
    const pct = Math.min(100, sink.level * 100);
    const bar = document.getElementById('bar-' + sink.name);
    if (bar) {
      bar.style.width = pct + '%';
      bar.style.background =
        `linear-gradient(90deg, ${levelColor(sink.level)}, var(--accent))`;
    }
    const badge = document.getElementById('badge-' + sink.name);
    if (badge) {
      badge.textContent = sink.state;
      badge.className = 'state-badge' + (sink.state === 'RUNNING' ? ' running' : '');
    }
    const ptag = document.getElementById('ptag-' + sink.name);
    if (ptag) ptag.textContent = sink.peers.length
      ? '🔗 ' + sink.peers.join(', ') : '';
    card.className = 'card' + (sink.state === 'RUNNING' ? ' active' : '');
  });
}

function renderVoice(voice) {
  const dot = document.getElementById('vpulse');
  const stat = document.getElementById('vstatus');
  dot.className = 'pulse-dot ' + (voice.status || '');
  stat.textContent = voice.status || 'offline';

  if (voice.last && voice.last !== lastTranscript) {
    lastTranscript = voice.last;
    history.unshift(voice.last);
    if (history.length > 6) history.pop();
    const box = document.getElementById('transcript-box');
    box.innerHTML = history.map((t, i) =>
      `<div class="${i===0?'new':'old'}" style="margin-bottom:${i<history.length-1?'4px':'0'}">
        ${i===0?'':'<span style="color:var(--muted);font-size:0.75em">['+i+'] </span>'}
        ${t}
      </div>`
    ).join('');
  }
}

function renderPeers(peers) {
  const body = document.getElementById('peers-body');
  if (!peers.length) {
    body.innerHTML = '<span class="empty">No peers connected</span>';
    return;
  }
  body.innerHTML = peers.map(p => `
    <div class="peer-row">
      <span><span class="dot on"></span><span class="peer-id">${p.peer_id}</span></span>
      <span class="peer-sink">${p.sink}</span>
      <span style="font-size:0.78rem;color:${levelColor(p.level)}">
        ${p.level > 0.01 ? '▊'.repeat(Math.ceil(p.level*5)) : '▁'}
      </span>
    </div>`).join('');
}

async function poll() {
  try {
    const r = await fetch(API);
    const d = await r.json();
    renderSinks(d.sinks);
    renderVoice(d.voice);
    renderPeers(d.peers);
  } catch(e) {
    document.getElementById('vstatus').textContent = 'server unreachable';
  }
}

poll();
setInterval(poll, 400);
</script>
</body>
</html>
"""


async def handle_monitor(request: web.Request) -> web.Response:
    return web.Response(text=MONITOR_HTML, content_type="text/html")



# ── App setup ─────────────────────────────────────────────────────────────────

async def on_startup(app: web.Application):
    log.info("unix-hub signal server starting …")
    os.environ["PULSE_SERVER"]         = PULSE_SERVER
    os.environ["DISPLAY"]              = DISPLAY
    os.environ["HF_HUB_OFFLINE"]       = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    ensure_base_sinks()
    log.info(f"Sinks: {list_sinks()}")
    proto = "https" if (TLS_CERT.exists() and TLS_KEY.exists()) else "http"
    log.info(f"Portal: {proto}://{HOST}:{PORT}/")
    
    # Resolve LAN IP dynamically
    import socket
    lan_ip = "192.168.40.113"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    log.info(f"LAN:    {proto}://{lan_ip}:{PORT}/")
    
    # Resolve Tailscale IP and Domain dynamically
    ts_ip = None
    ts_domain = None
    try:
        ts_ip = subprocess.run(["tailscale", "ip", "--4"], capture_output=True, text=True, timeout=1.0).stdout.strip()
        ts_status_proc = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=1.5)
        if ts_status_proc.returncode == 0:
            import json
            ts_status = json.loads(ts_status_proc.stdout)
            cert_domains = ts_status.get("CertDomains", [])
            if cert_domains:
                ts_domain = cert_domains[0]
            else:
                self_name = ts_status.get("Self", {}).get("HostName")
                magic_dns = ts_status.get("MagicDNSSuffix")
                if self_name and magic_dns:
                    ts_domain = f"{self_name}.{magic_dns}"
    except Exception:
        pass
    if ts_ip:
        log.info(f"Tailscale IP:     {proto}://{ts_ip}:{PORT}/")
    if ts_domain:
        log.info(f"Tailscale Domain: {proto}://{ts_domain}:{PORT}/")


async def handle_qrcode(request: web.Request) -> web.Response:
    """Generate QR code SVG for dynamic server LAN / Tailscale mobile portal URL."""
    try:
        import socket
        import io
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
        except Exception:
            local_ip = "127.0.0.1"
        finally:
            s.close()
            
        proto = "https" if request.secure else "http"
        port = request.host.split(":")[-1] if ":" in request.host else ("8090" if proto == "https" else "80")
        target_url = f"{proto}://{local_ip}:{port}/mobile"
        
        # Use qrcode library if available, else SVG fallback
        try:
            import qrcode
            import qrcode.image.svg
            img = qrcode.make(target_url, image_factory=qrcode.image.svg.SvgImage)
            buf = io.BytesIO()
            img.save(buf)
            svg_data = buf.getvalue().decode('utf-8')
            return web.Response(text=svg_data, content_type="image/svg+xml")
        except ImportError:
            # Basic SVG message fallback if qrcode package missing
            fallback_svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="260" height="260" viewBox="0 0 260 260">
              <rect width="260" height="260" fill="#1e1e2e"/>
              <text x="130" y="100" fill="#89b4fa" font-size="14" text-anchor="middle" font-family="sans-serif">Scan URL:</text>
              <text x="130" y="130" fill="#a6e3a1" font-size="12" text-anchor="middle" font-family="sans-serif">{target_url}</text>
              <text x="130" y="170" fill="#cdd6f4" font-size="11" text-anchor="middle" font-family="sans-serif">Install qrcode python package</text>
            </svg>'''
            return web.Response(text=fallback_svg, content_type="image/svg+xml")
    except Exception as e:
        return web.Response(text=f"Error: {e}", status=500)


async def start_background_tasks(app: web.Application):
    app["gui_cleanup_task"] = asyncio.create_task(gui_session_cleanup_loop())
    app["coordinator_sync_task"] = asyncio.create_task(coordinator_sync_loop())
    app["agent_telemetry_task"] = asyncio.create_task(agent_telemetry_loop())
    app["uptime_telemetry_task"] = asyncio.create_task(uptime_telemetry_loop())


async def cleanup_background_tasks(app: web.Application):
    app["gui_cleanup_task"].cancel()
    app["coordinator_sync_task"].cancel()
    app["agent_telemetry_task"].cancel()
    app["uptime_telemetry_task"].cancel()
    try:
        await app["gui_cleanup_task"]
    except asyncio.CancelledError:
        pass
    try:
        await app["coordinator_sync_task"]
    except asyncio.CancelledError:
        pass
    try:
        await app["agent_telemetry_task"]
    except asyncio.CancelledError:
        pass


async def on_shutdown(app: web.Application):
    log.info("Shutting down — closing all peer connections …")
    for peer_id in list(_peers.keys()):
        await _cleanup_peer(peer_id)
    
    # Close VNC graphical display sessions on shutdown
    log.info("Closing all active VNC/GUI display sessions …")
    for display in list(_gui_sessions.keys()):
        stop_gui_session(display)


# ── Voice Dictation, Superwhisper & In-Viewer Heads/Steer (UX Wins #2,#3,#8,#9,#10) ──

async def _run_cmd_async(
    cmd: list[str],
    timeout: float = 2.0,
    stdin_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess asynchronously with a strict timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError:
        return (-1, "", f"command not found: {cmd[0]}")
    except Exception as e:
        return (-1, "", str(e))

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(input=stdin_bytes), timeout=timeout
        )
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        except Exception:
            pass
        return (-1, "", "timeout")
    except Exception as e:
        return (-1, "", str(e))


def _parse_json_safe(raw: str):
    """Parse JSON string if valid, else return None."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _resolve_gui_display(token: str | None, display) -> int | None:
    """Resolve an X display number from a session token, explicit display, or fallback."""
    if token:
        disp, _ = _find_gui_session_by_token(token.strip())
        if disp is not None:
            return disp
    if display is not None and str(display).strip() != "":
        try:
            return int(str(display).strip().lstrip(":"))
        except ValueError:
            pass
    if _gui_sessions:
        return next(iter(_gui_sessions.keys()))
    if DISPLAY:
        try:
            return int(str(DISPLAY).strip().lstrip(":"))
        except ValueError:
            pass
    return None


def _read_voice_target_config() -> dict[str, str]:
    """Read active tmux voice target files from ~/.config/unix-hub/voice/."""
    base = Path.home() / ".config/unix-hub/voice"
    out: dict[str, str] = {}
    for key in ("session", "pane", "socket", "node"):
        p = base / f"target_{key}"
        out[key] = p.read_text().strip() if p.exists() else ""
    return out


async def _deliver_voice_text(
    text: str,
    mode: str,
    token: str = "",
    display=None,
    node_id: str = "",
) -> tuple[bool, dict]:
    """Route transcribed or injected text according to mode ('type'|'command'|'agent')."""
    clean_text = (text or "").strip()
    norm_mode = (mode or "type").strip().lower()
    if not clean_text:
        return (False, {"error": "empty text"})

    if norm_mode == "type":
        disp = _resolve_gui_display(token, display)
        if disp is None:
            return (False, {"error": "no target display"})
        env = {**os.environ, "DISPLAY": f":{disp}"}
        xdotool_bin = shutil.which("xdotool") or "xdotool"
        rc, _, err = await _run_cmd_async(
            [xdotool_bin, "type", "--clearmodifiers", "--delay", "12", "--", clean_text],
            timeout=10.0,
            env=env,
        )
        clip_ok = False
        xclip_bin = shutil.which("xclip")
        xsel_bin = shutil.which("xsel")
        if xclip_bin:
            c_rc, _, _ = await _run_cmd_async(
                [xclip_bin, "-selection", "clipboard"],
                timeout=2.0,
                stdin_bytes=clean_text.encode("utf-8"),
                env=env,
            )
            clip_ok = (c_rc == 0)
        elif xsel_bin:
            c_rc, _, _ = await _run_cmd_async(
                [xsel_bin, "--clipboard", "--input"],
                timeout=2.0,
                stdin_bytes=clean_text.encode("utf-8"),
                env=env,
            )
            clip_ok = (c_rc == 0)
        details = {"display": disp, "clipboard": clip_ok}
        if rc != 0:
            details["error"] = err.strip() or f"xdotool exited {rc}"
        return (rc == 0, details)

    if norm_mode == "command":
        voice_bin = shutil.which("voice")
        if voice_bin:
            cmd = [voice_bin, "route", clean_text, "--json"]
        else:
            pixos_bin = shutil.which("pixos") or "pixos"
            cmd = [pixos_bin, "voice", "do", clean_text]
        rc, out, err = await _run_cmd_async(cmd, timeout=10.0)
        parsed = _parse_json_safe(out)
        action_result = parsed if parsed is not None else {
            "returncode": rc,
            "stdout": out.strip(),
            "stderr": err.strip(),
        }
        return (rc == 0, {"action_result": action_result})

    if norm_mode == "agent":
        target_cfg = _read_voice_target_config()
        session = target_cfg.get("session", "")
        pane = target_cfg.get("pane", "")
        socket_name = target_cfg.get("socket", "") or "default"
        target_node = (node_id or target_cfg.get("node", "") or "local").strip()
        if not session and not pane:
            return (False, {"error": "no active tmux voice target configured"})
        tmux_target = pane if pane.startswith("%") else (f"{session}:{pane}" if pane else session)
        try:
            await run_tmux_cmd(target_node, socket_name, ["send-keys", "-t", tmux_target, "-l", clean_text])
            await run_tmux_cmd(target_node, socket_name, ["send-keys", "-t", tmux_target, "Enter"])
            return (True, {
                "target": {
                    "node": target_node,
                    "socket": socket_name,
                    "session": session,
                    "pane": pane,
                    "tmux_target": tmux_target,
                }
            })
        except Exception as e:
            return (False, {"error": str(e), "target": target_cfg})

    return (False, {"error": f"unsupported mode: {norm_mode}"})


def _audio_suffix_from_mime(mime_type: str, filename: str = "") -> str:
    """Pick a reasonable file extension from MIME type or filename."""
    mt = (mime_type or "").lower()
    if "wav" in mt:
        return ".wav"
    if "ogg" in mt or "opus" in mt:
        return ".ogg"
    if "mp4" in mt or "m4a" in mt:
        return ".m4a"
    if "mpeg" in mt or "mp3" in mt:
        return ".mp3"
    if "webm" in mt:
        return ".webm"
    if filename and "." in filename:
        ext = os.path.splitext(filename)[1]
        if ext:
            return ext
    return ".webm"


async def handle_voice_dictate(request: web.Request) -> web.Response:
    """POST /api/gui/voice/dictate (and /api/voice/dictate): transcribe audio and route by mode."""
    audio_bytes: bytes | None = None
    mime_type = "audio/webm"
    filename = ""
    text = ""
    mode = "type"
    token = ""
    display = None
    node_id = ""

    try:
        ctype = (request.content_type or "").lower()
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            async for part in reader:
                name = part.name or ""
                if name in ("audio", "file"):
                    audio_bytes = await part.read()
                    filename = part.filename or ""
                    if part.headers.get("Content-Type"):
                        mime_type = part.headers["Content-Type"]
                elif name == "mode":
                    mode = (await part.text()).strip() or mode
                elif name == "token":
                    token = (await part.text()).strip()
                elif name == "display":
                    display = (await part.text()).strip() or None
                elif name == "node_id":
                    node_id = (await part.text()).strip()
                elif name == "text":
                    text = (await part.text()).strip()
                elif name == "mime_type":
                    mime_type = (await part.text()).strip() or mime_type
        else:
            data = await request.json()
            text = (data.get("text") or "").strip()
            mode = (data.get("mode") or "type").strip()
            token = (data.get("token") or "").strip()
            display = data.get("display")
            node_id = (data.get("node_id") or "").strip()
            mime_type = (data.get("mime_type") or mime_type).strip()
            b64 = data.get("audio_base64") or ""
            if b64:
                if "," in b64 and b64.lstrip().startswith("data:"):
                    header, b64 = b64.split(",", 1)
                    if ";" in header and ":" in header:
                        mime_type = header.split(":", 1)[1].split(";", 1)[0]
                audio_bytes = base64.b64decode(b64)
    except Exception as e:
        return web.json_response({"status": "error", "message": f"invalid request: {e}"}, status=400)

    transcript = text
    transcribe_meta: dict = {}
    if audio_bytes:
        tmp_paths: list[str] = []
        try:
            suffix = _audio_suffix_from_mime(mime_type, filename)
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tf:
                tf.write(audio_bytes)
                in_path = tf.name
            tmp_paths.append(in_path)

            transcribe_path = in_path
            ffmpeg_bin = shutil.which("ffmpeg")
            if suffix != ".wav" and ffmpeg_bin:
                wav_path = in_path + ".wav"
                tmp_paths.append(wav_path)
                ff_rc, _, ff_err = await _run_cmd_async(
                    [ffmpeg_bin, "-y", "-i", in_path, "-ar", "16000", "-ac", "1", wav_path],
                    timeout=15.0,
                )
                if ff_rc == 0 and os.path.exists(wav_path):
                    transcribe_path = wav_path
                else:
                    transcribe_meta["ffmpeg_warning"] = ff_err.strip()

            whisper_bin = shutil.which("whisper") or "whisper"
            w_rc, w_out, w_err = await _run_cmd_async(
                [whisper_bin, "transcribe", transcribe_path, "--json"],
                timeout=30.0,
            )
            w_json = _parse_json_safe(w_out)
            if w_rc != 0:
                return web.json_response({
                    "status": "error",
                    "message": (w_json or {}).get("error") or w_err.strip() or "whisper transcribe failed",
                    "transcript": "",
                    "mode": mode,
                    "delivered": False,
                    "details": transcribe_meta,
                }, status=500)
            transcript = ((w_json or {}).get("text") or w_out or "").strip()
            if w_json and isinstance(w_json, dict):
                transcribe_meta["provider"] = w_json.get("provider")
        finally:
            for p in tmp_paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    delivered, details = await _deliver_voice_text(
        transcript, mode, token=token, display=display, node_id=node_id
    )
    if transcribe_meta:
        details.update(transcribe_meta)
    return web.json_response({
        "status": "ok",
        "transcript": transcript,
        "mode": (mode or "type").strip().lower(),
        "delivered": delivered,
        "details": details,
    })


async def handle_voice_inject(request: web.Request) -> web.Response:
    """POST /api/gui/voice/inject (and /api/voice/inject): deliver pre-transcribed text."""
    try:
        data = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"invalid json: {e}"}, status=400)

    text = (data.get("text") or "").strip()
    mode = (data.get("mode") or "type").strip()
    token = (data.get("token") or "").strip()
    display = data.get("display")
    node_id = (data.get("node_id") or "").strip()

    delivered, details = await _deliver_voice_text(
        text, mode, token=token, display=display, node_id=node_id
    )
    return web.json_response({
        "status": "ok",
        "transcript": text,
        "mode": mode.lower(),
        "delivered": delivered,
        "details": details,
    })


async def handle_superwhisper_status(request: web.Request) -> web.Response:
    """GET /api/gui/voice/superwhisper/status (and /api/voice/superwhisper/status)."""
    sw_bin = shutil.which("superwhisper")
    if not sw_bin:
        return web.json_response({
            "available": False,
            "phase": "unavailable",
            "mode": None,
            "tone": None,
            "language": None,
            "last_dictation": "",
        })

    results = await asyncio.gather(
        _run_cmd_async([sw_bin, "status"], timeout=2.0),
        _run_cmd_async([sw_bin, "models", "show"], timeout=2.0),
        _run_cmd_async([sw_bin, "general", "show"], timeout=2.0),
        _run_cmd_async([sw_bin, "read"], timeout=2.0),
        return_exceptions=True,
    )

    parsed: list[dict] = []
    any_ok = False
    for res in results:
        if isinstance(res, tuple):
            rc, out, _ = res
            data = _parse_json_safe(out)
            if rc == 0 and isinstance(data, dict):
                any_ok = True
                parsed.append(data)
                continue
        parsed.append({})

    status_d, models_d, general_d, read_d = parsed
    workers = status_d.get("workers") if isinstance(status_d.get("workers"), dict) else {}
    asr = workers.get("asr") if isinstance(workers.get("asr"), dict) else {}
    cfg = general_d.get("config") if isinstance(general_d.get("config"), dict) else {}
    last_d = status_d.get("last") if isinstance(status_d.get("last"), dict) else {}

    mode = models_d.get("active") or workers.get("asr_backend") or asr.get("backend")
    last_dictation = (
        read_d.get("text")
        or read_d.get("inserted_text")
        or last_d.get("text")
        or last_d.get("inserted_text")
        or ""
    )

    return web.json_response({
        "available": any_ok,
        "phase": status_d.get("phase", "unavailable" if not any_ok else "unknown"),
        "mode": mode,
        "tone": cfg.get("tone"),
        "language": cfg.get("language"),
        "last_dictation": last_dictation,
    })


async def handle_superwhisper_control(request: web.Request) -> web.Response:
    """POST /api/gui/voice/superwhisper/control (and /api/voice/superwhisper/control)."""
    sw_bin = shutil.which("superwhisper")
    if not sw_bin:
        return web.json_response({"status": "error", "message": "superwhisper not installed"}, status=503)

    try:
        data = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"invalid json: {e}"}, status=400)

    action = (data.get("action") or "").strip()
    value = data.get("value")

    if action == "select_mode":
        if not value or not isinstance(value, str):
            return web.json_response({"status": "error", "message": "missing mode value"}, status=400)
        cmd = [sw_bin, "models", "select", value.strip()]
        timeout = 5.0
    elif action == "set_tone":
        if not value or not isinstance(value, str):
            return web.json_response({"status": "error", "message": "missing tone value"}, status=400)
        cmd = [sw_bin, "general", "set", "tone", json.dumps(value.strip())]
        timeout = 5.0
    elif action == "read":
        cmd = [sw_bin, "read"]
        timeout = 2.0
    else:
        return web.json_response({"status": "error", "message": f"unsupported action: {action}"}, status=400)

    rc, out, err = await _run_cmd_async(cmd, timeout=timeout)
    parsed = _parse_json_safe(out)
    return web.json_response({
        "status": "ok" if rc == 0 else "error",
        "action": action,
        "result": parsed if parsed is not None else out.strip(),
        "error": err.strip() if rc != 0 else "",
    }, status=200 if rc == 0 else 500)


async def handle_gui_heads(request: web.Request) -> web.Response:
    """GET /api/gui/heads: merge active _gui_sessions with `atop heads`."""
    heads: list[dict] = []
    seen_slots: set[int] = set()

    for display, session in list(_gui_sessions.items()):
        token = session.get("token", "")
        cmd_str = str(session.get("command", "app"))
        kind = session.get("kind") or ("waypipe" if "waypipe" in cmd_str.lower() else "vnc")
        node_id = session.get("node_id", "local")
        provenance = session.get("provenance") or ("agent" if "agent" in cmd_str.lower() else "user")
        slot = session.get("slot")
        if isinstance(slot, int):
            seen_slots.add(slot)
        heads.append({
            "id": token or f"display-{display}",
            "label": f"{cmd_str} (:{display})",
            "slot": slot,
            "kind": kind,
            "token": token,
            "display": display,
            "node_id": node_id,
            "provenance": provenance,
            "stream_url": f"/vnc?token={token}&provenance={provenance}" if token else "",
        })

    atop_bin = shutil.which("atop")
    if atop_bin:
        rc, out, _ = await _run_cmd_async([atop_bin, "heads"], timeout=1.5)
        atop_data = _parse_json_safe(out) if rc == 0 else None
        if isinstance(atop_data, dict) and atop_data.get("ok"):
            slot_num = atop_data.get("slot", 1)
            node_name = atop_data.get("node", "local")
            disp_name = atop_data.get("display", "")
            for h in atop_data.get("heads", []):
                if not isinstance(h, dict):
                    continue
                head_num = h.get("head", 1)
                output_name = h.get("output") or f"head-{head_num}"
                verdict = h.get("verdict") or ""
                input_allowed = h.get("input_allowed", True)
                provenance = "user" if input_allowed else "agent"
                label = f"Slot {slot_num} · {output_name}" + (f" ({verdict})" if verdict else "")
                heads.append({
                    "id": str(slot_num) if head_num == 1 else f"{slot_num}:{head_num}",
                    "label": label,
                    "slot": slot_num,
                    "kind": "atop",
                    "token": "",
                    "display": disp_name,
                    "node_id": node_name,
                    "provenance": provenance,
                    "stream_url": "",
                })

    return web.json_response({"heads": heads})


async def handle_gui_steer(request: web.Request) -> web.Response:
    """POST /api/gui/steer: run `atop steer <action> <head>` or `atop force-input`."""
    try:
        data = await request.json()
    except Exception as e:
        return web.json_response({"status": "error", "message": f"invalid json: {e}"}, status=400)

    head = str(data.get("head") or "").strip()
    action = (data.get("action") or "").strip().lower()
    if action not in ("pause", "yield", "force-input"):
        return web.json_response({"status": "error", "message": f"invalid action: {action}"}, status=400)
    if not head and action != "force-input":
        return web.json_response({"status": "error", "message": "missing head"}, status=400)

    atop_bin = shutil.which("atop")
    if not atop_bin:
        return web.json_response({"status": "error", "message": "atop not installed"}, status=503)

    if action in ("pause", "yield"):
        cmd = [atop_bin, "steer", action, head, "--json"]
    else:
        # atop force-input (input-reenable) accepts --slot <N> or --all
        slot_match = re.search(r"(\d+)$", head.split(":")[0]) if head else None
        if slot_match:
            cmd = [atop_bin, "force-input", "--slot", slot_match.group(1)]
        else:
            cmd = [atop_bin, "force-input", "--all"]

    rc, out, err = await _run_cmd_async(cmd, timeout=3.0)
    parsed = _parse_json_safe(out)
    return web.json_response({
        "status": "ok" if rc == 0 else "error",
        "head": head,
        "action": action,
        "result": parsed if parsed is not None else out.strip(),
        "error": err.strip() if rc != 0 else "",
    }, status=200 if rc == 0 else 500)


def make_app() -> web.Application:
    app = web.Application()
    static_path = PORTAL_DIR / "web" / "static"
    if not static_path.exists():
        static_path = BASE_DIR / "ui-web-portal" / "web" / "static"
    app.router.add_static("/static", path=str(static_path), name="static")
    vault_path = Path("/home/super/Documents/mya")
    if vault_path.exists():
        app.router.add_static("/vault", path=str(vault_path), name="vault")
    app.on_startup.append(on_startup)
    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(cleanup_background_tasks)
    app.on_shutdown.append(on_shutdown)
    app.router.add_get("/",                  handle_portal)
    app.router.add_get("/agent-box",         handle_agent_box)
    app.router.add_get("/vnc",                handle_vnc)
    app.router.add_get("/vnc_test",           handle_vnc_test)
    app.router.add_get("/protocol_sandbox",  handle_protocol_sandbox)
    app.router.add_get("/obsidian",          handle_obsidian)
    app.router.add_get("/obsidian/native",   handle_obsidian_native)
    app.router.add_get("/desktop",           handle_desktop_portal)
    app.router.add_get("/desktop/{tab}",     handle_desktop_portal)
    app.router.add_get("/mobile",            handle_mobile_portal)
    app.router.add_get("/mobile/{tab}",      handle_mobile_portal)
    app.router.add_get("/manifest.json",    handle_manifest)
    app.router.add_get("/sw.js",             handle_service_worker)
    app.router.add_get("/icon.png",          handle_icon_512)
    app.router.add_get("/icon-256.png",      handle_icon_256)
    app.router.add_get("/icon-128.png",      handle_icon_128)
    app.router.add_get("/terminal",          handle_terminal)
    app.router.add_get("/ws/tmux",           handle_tmux_websocket)
    app.router.add_get("/api/tmux/sockets",  handle_list_sockets)
    app.router.add_get("/api/tmux/nodes",    handle_list_nodes)
    app.router.add_get("/api/tmux/sessions", handle_list_sessions)
    app.router.add_get("/api/tmux/target",   handle_get_target)
    app.router.add_post("/api/tmux/manage",  handle_tmux_manage)
    app.router.add_post("/api/tmux/target",  handle_set_target)
    app.router.add_post("/api/upload-clipboard-image", handle_upload_clipboard_image)
    app.router.add_get("/api/tmux/size",     handle_session_size)
    app.router.add_get("/api/workspace/themes", handle_workspace_themes)
    app.router.add_get("/api/workspace/layouts", handle_workspace_layouts)
    app.router.add_post("/api/workspace/apply-theme", handle_workspace_apply_theme)
    app.router.add_post("/api/workspace/apply-layout", handle_workspace_apply_layout)
    app.router.add_get("/api/tmux/tree",     handle_tmux_tree)
    app.router.add_post("/api/tmux/select-window", handle_select_window)
    app.router.add_post("/api/tmux/select-pane", handle_select_pane)
    app.router.add_post("/api/tmux/toggle-max", handle_toggle_max)
    app.router.add_post("/api/tmux/load-profile", handle_load_profile)
    app.router.add_post("/api/tmux/save-profile", handle_save_profile_tmux)
    app.router.add_post("/api/tmux/apply-preset-layout", handle_apply_preset_layout)
    app.router.add_post("/api/tmux/cycle-layout", handle_cycle_layout)
    app.router.add_get("/monitor",           handle_monitor)
    app.router.add_get("/api/status",        handle_api_status)
    app.router.add_get("/api/obsidian/plugins", handle_list_obsidian_plugins)
    app.router.add_get("/api/vault/files",    handle_list_vault_files)
    app.router.add_get("/api/workspace/themes", handle_workspace_themes)
    app.router.add_get("/api/tmux/windows",     handle_tmux_windows)
    app.router.add_get("/api/vault/file",     handle_get_vault_file)
    app.router.add_post("/api/vault/save",    handle_save_vault_file)
    app.router.add_get("/api/vaults",        handle_list_vaults)
    app.router.add_post("/api/vaults/create", handle_create_vault)
    app.router.add_get("/api/plugins",       handle_list_plugins)
    app.router.add_post("/api/plugins",      handle_save_plugin)
    app.router.add_delete("/api/plugins/{filename}", handle_delete_plugin)
    app.router.add_post("/offer",            handle_offer)
    app.router.add_post("/ice",              handle_ice)
    app.router.add_delete("/peer/{peer_id}", handle_disconnect)
    app.router.add_get("/sinks",             handle_list_sinks)
    app.router.add_post("/sink",             handle_create_sink)
    app.router.add_get("/api/profiles",      handle_list_profiles_proxy)
    app.router.add_post("/api/profiles/{profile_id}/apply", handle_apply_profile_proxy)
    app.router.add_post("/api/profiles/clear", handle_clear_profile_proxy)
    
    # VNC & Guacamole endpoints
    app.router.add_post("/api/gui/start",    handle_gui_start)
    app.router.add_post("/api/gui/resize",   handle_gui_resize)
    app.router.add_post("/api/gui/stop",     handle_gui_stop)
    app.router.add_post("/api/gui/relaunch", handle_gui_relaunch)

    app.router.add_get("/api/gui/sessions",  handle_gui_list)
    app.router.add_get("/api/gui/windows",   handle_gui_windows)
    app.router.add_get("/api/gui/heads",     handle_gui_heads)
    app.router.add_post("/api/gui/steer",    handle_gui_steer)
    app.router.add_post("/api/gui/voice/dictate", handle_voice_dictate)
    app.router.add_post("/api/voice/dictate",     handle_voice_dictate)
    app.router.add_post("/api/gui/voice/inject",  handle_voice_inject)
    app.router.add_post("/api/voice/inject",      handle_voice_inject)
    app.router.add_get("/api/gui/voice/superwhisper/status",  handle_superwhisper_status)
    app.router.add_get("/api/voice/superwhisper/status",      handle_superwhisper_status)
    app.router.add_post("/api/gui/voice/superwhisper/control", handle_superwhisper_control)
    app.router.add_post("/api/voice/superwhisper/control",     handle_superwhisper_control)
    app.router.add_get("/api/waypipe/apps",  handle_api_waypipe_apps)
    app.router.add_get("/ws/guac",           handle_guacamole_tunnel)
    
    # Waypipe App Forwarding endpoints
    app.router.add_post("/api/waypipe/start",    handle_waypipe_start)
    app.router.add_post("/api/waypipe/stop",     handle_waypipe_stop)
    app.router.add_get("/api/waypipe/sessions",  handle_waypipe_list)

    app.router.add_post("/api/agents/spawn", handle_agent_spawn)
    app.router.add_post("/api/agents/{agent_id}/pause", handle_agent_pause)
    app.router.add_post("/api/agents/{agent_id}/resume", handle_agent_resume)
    app.router.add_post("/api/agents/{agent_id}/kill",  handle_agent_kill)
    app.router.add_post("/api/agents/{agent_id}/loop-mode", handle_agent_loop_mode)
    app.router.add_post("/api/agents/{agent_id}/send-input", handle_agent_send_input)
    app.router.add_get("/api/agents",        handle_list_agents)
    app.router.add_get("/api/qrcode",        handle_qrcode)
    app.router.add_get("/ws/portal",         handle_portal_websocket)
    app.router.add_get("/ws/obsidian_ipc",    handle_obsidian_ipc_websocket)
    return app


def _default_cert():
    if TLS_CERT.exists() and TLS_KEY.exists():
        return str(TLS_CERT), str(TLS_KEY)
    if TLS_CERT_LEGACY.exists() and TLS_KEY_LEGACY.exists():
        log.warning("Using legacy unix-hub TLS cert; run "
                    "pixos_audio_config migrate to move it under "
                    "~/.config/pixos/tls/")
        return str(TLS_CERT_LEGACY), str(TLS_KEY_LEGACY)
    return str(TLS_CERT), str(TLS_KEY)


def main():
    global COORDINATOR_URL
    import argparse
    import ssl
    parser = argparse.ArgumentParser(description="pixos-audio-portal Signal Server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    _cert, _key = _default_cert()
    parser.add_argument("--cert", default=_cert)
    parser.add_argument("--key",  default=_key)
    parser.add_argument("--no-tls", action="store_true",
                        help="Disable TLS (HTTP only, getUserMedia won't work remotely)")
    parser.add_argument("--coordinator", default=COORDINATOR_URL,
                        help="Coordinator server URL (default: http://127.0.0.1:8095)")
    args = parser.parse_args()

    COORDINATOR_URL = args.coordinator

    os.environ["PULSE_SERVER"] = PULSE_SERVER
    os.environ["DISPLAY"]      = DISPLAY

    ssl_ctx = None
    if not args.no_tls and Path(args.cert).exists() and Path(args.key).exists():
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(args.cert, args.key)
        proto = "https"
        log.info(f"TLS enabled — cert: {args.cert}")
    else:
        proto = "http"
        if not args.no_tls:
            log.warning("TLS cert not found — running HTTP only (getUserMedia blocked remotely)")

    app = make_app()

    async def start_http_redirect_server(app):
        if not ssl_ctx:
            return
        http_port = 8089
        async def handle_http_request(reader, writer):
            try:
                data = await reader.read(4096)
                if not data:
                    writer.close()
                    return
                lines = data.decode('utf-8', errors='ignore').split('\r\n')
                path = "/"
                host_hdr = None
                if lines and lines[0]:
                    parts = lines[0].split(' ')
                    if len(parts) > 1:
                        path = parts[1]
                for line in lines:
                    if line.lower().startswith('host:'):
                        host_hdr = line.split(':', 1)[1].strip().split(':')[0]
                        break
                target_host = host_hdr if host_hdr else args.host
                if target_host == "0.0.0.0":
                    target_host = "localhost"
                redirect_url = f"https://{target_host}:{args.port}{path}"
                resp = (
                    f"HTTP/1.1 307 Temporary Redirect\r\n"
                    f"Location: {redirect_url}\r\n"
                    f"Content-Length: 0\r\n"
                    f"Connection: close\r\n\r\n"
                )
                writer.write(resp.encode('utf-8'))
                await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass

        try:
            server = await asyncio.start_server(handle_http_request, None, http_port)
            log.info(f"HTTP->HTTPS auto-redirect server listening on http://0.0.0.0:{http_port}/ -> https://0.0.0.0:{args.port}/")
            app['http_redirect_server'] = server
        except Exception as e:
            log.warning(f"Could not bind HTTP redirect server on port {http_port}: {e}")

    app.on_startup.append(start_http_redirect_server)
    log.info(f"Starting on {proto}://{args.host}:{args.port}/")
    web.run_app(app, host=args.host, port=args.port, ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
