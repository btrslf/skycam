#!/usr/bin/env python3
"""
SkyCam Bridge — Lightweight outbound LAN-to-Cloud bridge for SKYCAM.live.

Runs on any device on your local network (Docker, Raspberry Pi, Home Assistant,
Synology NAS, Mac, or Linux) alongside go2rtc:
  - Zero port forwarding required; works behind NAT, CGNAT, and Starlink.
  - Speaks RTSP/RTSPS, ONVIF, Reolink, Tapo, UniFi, HomeKit, Nest, Ring, Wyze,
    HLS, MJPEG, JPEG, and USB webcams via bundled go2rtc.
  - Strictly passthrough (-c:v copy, 0% GPU/CPU transcode) for modern H.264 / H.265
    1080p–8K cameras.
  - On-demand streaming: uploads 0 bytes/sec while idle; wakes in <1s when a viewer
    opens your camera on SKYCAM.live.
  - Idle snapshot support: serves single full-res JPEG frames on request so
    SKYCAM.live nighttime 3D star calibration works even while live video is asleep.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("skycam-bridge")


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


class Go2RtcRunner:
    """Supervises a local go2rtc process configured for the user's CAMERA_URL."""

    def __init__(self, camera_url: str, api_port: int = 1984, rtsp_port: int = 8554) -> None:
        self.camera_url = camera_url
        self.api_port = api_port
        self.rtsp_port = rtsp_port
        self.api_base = f"http://127.0.0.1:{api_port}"
        self.rtsp_url = f"rtsp://127.0.0.1:{rtsp_port}/skycam"
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._cfg_file: Optional[Path] = None

    def start(self) -> bool:
        go2rtc_bin = shutil.which("go2rtc")
        if not go2rtc_bin:
            log.warning("go2rtc binary not found in PATH — falling back to direct CAMERA_URL")
            self.rtsp_url = self.camera_url
            return False

        cfg_dir = Path(tempfile.mkdtemp(prefix="skycam-go2rtc-"))
        self._cfg_file = cfg_dir / "go2rtc.yaml"
        # JSON is valid YAML 1.2 and safely escapes credentials/special chars in camera_url
        cfg = {
            "api": {"listen": f"127.0.0.1:{self.api_port}"},
            "rtsp": {"listen": f"127.0.0.1:{self.rtsp_port}"},
            "webrtc": {"listen": ""},
            "streams": {"skycam": [self.camera_url]},
        }
        self._cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        log.info("Starting bundled go2rtc on 127.0.0.1:%d (RTSP :%d)", self.api_port, self.rtsp_port)
        self._proc = subprocess.Popen(
            [go2rtc_bin, "-config", str(self._cfg_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Wait up to 8s for API readiness
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err = (self._proc.stderr.read() if self._proc.stderr else b"").decode("utf-8", errors="replace")
                log.error("go2rtc exited early: %s", err[:300])
                return False
            try:
                with urllib.request.urlopen(f"{self.api_base}/api", timeout=1.5) as r:
                    if r.status == 200:
                        log.info("go2rtc ready (stream registered as 'skycam')")
                        return True
            except Exception:
                time.sleep(0.25)
        log.warning("go2rtc did not respond in time; continuing with direct RTSP fallback")
        self.rtsp_url = self.camera_url
        return False

    def grab_jpeg(self) -> Optional[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            try:
                with urllib.request.urlopen(f"{self.api_base}/api/frame.jpeg?src=skycam", timeout=10) as r:
                    data = r.read(8 * 1024 * 1024)
                    if data.startswith(b"\xff\xd8\xff"):
                        return data
            except Exception as exc:
                log.debug("go2rtc frame.jpeg failed (%s); falling back to ffmpeg", exc)
        # Fallback: single frame via ffmpeg
        try:
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
            if self.rtsp_url.lower().startswith(("rtsp://", "rtsps://")):
                cmd.extend(["-rtsp_transport", "tcp", "-timeout", "8000000"])
            cmd.extend(
                [
                    "-i",
                    self.rtsp_url,
                    "-an",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "pipe:1",
                ]
            )
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
            if res.returncode == 0 and res.stdout.startswith(b"\xff\xd8\xff"):
                return res.stdout
        except Exception as exc:
            log.warning("Snapshot capture failed: %s", exc)
        return None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._cfg_file is not None:
            try:
                shutil.rmtree(self._cfg_file.parent, ignore_errors=True)
            except Exception:
                pass


def probe_local_stream(stream_url: str) -> tuple[str, int, int, float]:
    """Probe local camera/go2rtc stream; returns (codec 'h264'|'h265', width, height, fps)."""
    cmd = ["ffprobe", "-v", "error"]
    if stream_url.lower().startswith(("rtsp://", "rtsps://")):
        cmd.extend(["-rtsp_transport", "tcp", "-timeout", "10000000"])
    cmd.extend(
        [
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,r_frame_rate,avg_frame_rate",
            "-of",
            "json",
            stream_url,
        ]
    )
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip()[:250] or "ffprobe failed")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("No video stream found")
    st = streams[0]
    raw_codec = str(st.get("codec_name") or "").lower()
    codec = "h265" if raw_codec in ("hevc", "h265") else ("h264" if raw_codec == "h264" else raw_codec)
    w = int(st.get("width") or 0)
    h = int(st.get("height") or 0)
    fps = 0.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        val = str(st.get(key) or "")
        if "/" in val:
            n, d = val.split("/", 1)
            if float(d) > 0:
                fps = round(float(n) / float(d), 2)
                if fps > 0:
                    break
    return codec, w, h, fps


class HlsPusher:
    """
    Runs local zero-transcode `ffmpeg -c:v copy` into a temp directory and uploads
    completed segments + index.m3u8 via HTTPS PUT to SKYCAM.live.
    """

    def __init__(
        self,
        *,
        server_url: str,
        cam_id: str,
        token: str,
        input_url: str,
        codec: str,
        hls_time: int = 2,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.cam_id = cam_id
        self.token = token
        self.input_url = input_url
        self.codec = codec
        self.hls_time = hls_time

        self._work_dir: Optional[Path] = None
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._uploaded: set[str] = set()
        self._last_pl_bytes: bytes = b""

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _put_bytes(self, rel_path: str, data: bytes, content_type: str) -> bool:
        url = f"{self.server_url}/api/ingest/{urllib.parse.quote(self.cam_id, safe='')}/{rel_path}"
        req = urllib.request.Request(
            url,
            data=data,
            method="PUT",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": content_type,
                "User-Agent": "skycam-bridge/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            log.warning("PUT %s failed (HTTP %d)", rel_path, exc.code)
            return False
        except Exception as exc:
            log.warning("PUT %s error: %s", rel_path, exc)
            return False

    def start(self) -> None:
        if self.is_running():
            return
        self.stop()
        self._stop_ev.clear()
        self._uploaded.clear()
        self._last_pl_bytes = b""
        self._work_dir = Path(tempfile.mkdtemp(prefix="skycam-hls-"))
        run_id = secrets.token_hex(8)

        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        if self.input_url.lower().startswith(("rtsp://", "rtsps://")):
            cmd.extend(["-rtsp_transport", "tcp", "-timeout", "10000000"])
        cmd.extend(["-fflags", "+genpts+discardcorrupt", "-i", self.input_url, "-map", "0:v:0", "-an", "-sn", "-dn", "-c:v", "copy"])

        if self.codec == "h265":
            cmd.extend(
                [
                    "-tag:v",
                    "hvc1",
                    "-bsf:v",
                    "filter_units=remove_types=38|39|40",
                    "-f",
                    "hls",
                    "-hls_segment_type",
                    "fmp4",
                    "-hls_fmp4_init_filename",
                    f"init_{run_id}.mp4",
                    "-hls_time",
                    str(self.hls_time),
                    "-hls_list_size",
                    "5",
                    "-hls_delete_threshold",
                    "2",
                    "-hls_flags",
                    "delete_segments+independent_segments+temp_file",
                    "-hls_segment_filename",
                    str(self._work_dir / f"seg_{run_id}_%06d.m4s"),
                    str(self._work_dir / "index.m3u8"),
                ]
            )
        else:
            cmd.extend(
                [
                    "-f",
                    "hls",
                    "-hls_time",
                    str(self.hls_time),
                    "-hls_list_size",
                    "5",
                    "-hls_delete_threshold",
                    "2",
                    "-hls_flags",
                    "delete_segments+independent_segments+temp_file",
                    "-hls_segment_filename",
                    str(self._work_dir / f"seg_{run_id}_%06d.ts"),
                    str(self._work_dir / "index.m3u8"),
                ]
            )

        log.info("Starting local passthrough stream (%s -c:v copy)", self.codec.upper())
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self._thread = threading.Thread(target=self._watch_and_upload, daemon=True)
        self._thread.start()

    def _watch_and_upload(self) -> None:
        assert self._work_dir is not None
        while not self._stop_ev.is_set():
            if self._proc is None or self._proc.poll() is not None:
                break
            try:
                entries = list(self._work_dir.iterdir())
            except OSError:
                time.sleep(0.15)
                continue

            # 1. Upload init_*.mp4 first, then new seg_*.ts / seg_*.m4s BEFORE index.m3u8
            inits = sorted(e for e in entries if e.is_file() and e.name.startswith("init_") and e.name.endswith(".mp4"))
            segs = sorted(
                e
                for e in entries
                if e.is_file() and e.name.startswith("seg_") and (e.name.endswith(".ts") or e.name.endswith(".m4s"))
            )
            for f in inits + segs:
                if f.name in self._uploaded:
                    continue
                try:
                    data = f.read_bytes()
                except OSError:
                    continue
                if not data:
                    continue
                ctype = "video/mp4" if f.name.endswith((".mp4", ".m4s")) else "video/mp2t"
                if self._put_bytes(f"{self.codec}/{f.name}", data, ctype):
                    self._uploaded.add(f.name)
                    if len(self._uploaded) > 64:
                        self._uploaded = set(list(self._uploaded)[-32:])

            # 2. Upload index.m3u8 whenever it changes
            pl = self._work_dir / "index.m3u8"
            if pl.is_file():
                try:
                    pl_bytes = pl.read_bytes()
                except OSError:
                    pl_bytes = b""
                if pl_bytes and pl_bytes != self._last_pl_bytes:
                    if self._put_bytes(f"{self.codec}/index.m3u8", pl_bytes, "application/vnd.apple.mpegurl"):
                        self._last_pl_bytes = pl_bytes

            time.sleep(0.15)

    def stop(self) -> None:
        self._stop_ev.set()
        if self._proc is not None:
            log.info("Stopping local stream (idle — 0 bytes/sec)")
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        if self._work_dir is not None:
            shutil.rmtree(self._work_dir, ignore_errors=True)
            self._work_dir = None


def upload_snapshot(server_url: str, cam_id: str, token: str, jpg_bytes: bytes) -> bool:
    url = f"{server_url.rstrip('/')}/api/ingest/{urllib.parse.quote(cam_id, safe='')}/snapshot.jpg"
    req = urllib.request.Request(
        url,
        data=jpg_bytes,
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "image/jpeg",
            "User-Agent": "skycam-bridge/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log.warning("Snapshot upload failed: %s", exc)
        return False


def main() -> int:
    server_url = env_str("SKYCAM_SERVER", "https://skycam.live").rstrip("/")
    cam_id = env_str("SKYCAM_CAM_ID")
    token = env_str("SKYCAM_TOKEN")
    camera_url = env_str("CAMERA_URL")
    force_codec = env_str("FORCE_CODEC").lower()

    if not cam_id or not token or not camera_url:
        log.error("Missing required env vars: SKYCAM_CAM_ID, SKYCAM_TOKEN, CAMERA_URL")
        return 2

    stop_flag = threading.Event()

    def _on_sig(_signum: int, _frame: Any) -> None:
        log.info("Shutting down skycam-bridge...")
        stop_flag.set()

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    go2rtc = Go2RtcRunner(camera_url)
    go2rtc.start()

    # Probe stream codec & quality
    codec, width, height, fps = "h264", 0, 0, 0.0
    while not stop_flag.is_set():
        try:
            codec, width, height, fps = probe_local_stream(go2rtc.rtsp_url)
            if force_codec in ("h264", "h265"):
                codec = force_codec
            if codec not in ("h264", "h265"):
                log.error(
                    "Camera codec is '%s'. Passthrough requires H.264 or H.265 (HEVC). "
                    "Switch camera encoding to H.264/H.265 or configure a go2rtc ffmpeg source.",
                    codec,
                )
                time.sleep(15)
                continue
            log.info("Probed local camera: %dx%d %s @ %.1f fps", width, height, codec.upper(), fps)
            if height > 0 and height < 1000:
                log.warning("Camera resolution is below 1080p (%dx%d) — check main stream URL!", width, height)
            break
        except Exception as exc:
            log.warning("Waiting for local camera (%s) — retrying in 5s...", exc)
            stop_flag.wait(5.0)

    if stop_flag.is_set():
        go2rtc.stop()
        return 0

    pusher = HlsPusher(
        server_url=server_url,
        cam_id=cam_id,
        token=token,
        input_url=go2rtc.rtsp_url,
        codec=codec,
    )

    res_str = f"{width}x{height}" if width and height else ""
    cur_action = "idle"
    log.info("Connected to %s for camera '%s' (idle until viewer opens stream)", server_url, cam_id)

    try:
        while not stop_flag.is_set():
            qs = urllib.parse.urlencode(
                {
                    "cam": cam_id,
                    "codec": codec,
                    "res": res_str,
                    "fps": f"{fps:.1f}",
                    "prev": cur_action,
                    "timeout": "25",
                }
            )
            poll_url = f"{server_url}/api/bridge/v1/poll?{qs}"
            req = urllib.request.Request(
                poll_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "skycam-bridge/1.0",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=35) as resp:
                    cmd_obj = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    log.error("Bridge token rejected (HTTP %d) — check SKYCAM_TOKEN", exc.code)
                    pusher.stop()
                    stop_flag.wait(15.0)
                    continue
                log.warning("Poll HTTP %d — retrying in 3s", exc.code)
                stop_flag.wait(3.0)
                continue
            except Exception as exc:
                log.warning("Poll error (%s) — retrying in 3s", exc)
                stop_flag.wait(3.0)
                continue

            action = str(cmd_obj.get("action") or "idle").lower()
            want_snap = bool(cmd_obj.get("snapshot", False))

            if want_snap:
                jpg = go2rtc.grab_jpeg()
                if jpg:
                    if upload_snapshot(server_url, cam_id, token, jpg):
                        log.info("Uploaded calibration snapshot (%d KB)", len(jpg) // 1024)

            if action == "stream":
                if not pusher.is_running():
                    pusher.start()
                cur_action = "stream"
            else:
                if pusher.is_running():
                    pusher.stop()
                cur_action = "idle"
    finally:
        pusher.stop()
        go2rtc.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
