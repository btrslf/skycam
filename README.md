# SkyCam Bridge (`go2rtc`-powered)

Connect any modern **1080p–8K** camera on your **private home LAN** to [SKYCAM.live](https://skycam.live) with **zero port forwarding** (works behind home routers, NAT, CGNAT, and Starlink).

## Features
- **Zero port forwarding:** Connects outbound over HTTPS (port 443) to `skycam.live`.
- **On-demand passthrough (`-c:v copy`):** Uploads **0 bytes/sec** while nobody is watching; wakes in `< 1s` when a viewer opens your camera and streams zero-loss H.264 or H.265 (fMP4) with 0% transcode load.
- **Broad camera compatibility via bundled [`go2rtc`](https://github.com/AlexxIT/go2rtc):**
  - IP / PoE cameras: `rtsp://`, `rtsps://`, `onvif://user:pass@192.168.1.50`
  - Brand native protocols: `reolink://`, `tapo://`, `homekit://`, `nest://`, `ring://`, `wyze://`
  - UniFi Protect: `rtsps://192.168.1.1:7441/...`
  - Local/public HLS: `https://.../index.m3u8`
- **Automatic 3D star calibration:** Captures on-demand full-resolution JPEG snapshots while idle so SKYCAM.live can automatically align live aircraft radar, 3D terrain line-of-sight, stars, constellations, and planets to your sky view.
- **Privacy by default:** Audio is stripped automatically; your camera starts private (visible only to you) and tokens can be rotated anytime.

## Quick Start (Docker)

1. Sign in at **[skycam.live](https://skycam.live)**, open **My Cameras → + Add Camera**, and choose **Private LAN Camera (SkyCam Bridge / go2rtc)**.
2. Save to generate your **Camera ID** and **Bridge Token** (`skc_...`).
3. Run on any Docker host, Raspberry Pi (`arm64`), NAS, Linux box, Mac, or PC on the same LAN as your camera:

```bash
git clone https://github.com/btrslf/skycam.git
cd skycam
docker build -t skycam-bridge .

docker run -d --name skycam-bridge --restart unless-stopped --network host \
  -e SKYCAM_SERVER="https://skycam.live" \
  -e SKYCAM_CAM_ID="<your-camera-id>" \
  -e SKYCAM_TOKEN="skc_<your-token>" \
  -e CAMERA_URL="rtsp://user:pass@192.168.1.50:554/Preview_01_main" \
  skycam-bridge
```

Or edit `docker-compose.yml` and run:

```bash
docker compose up -d --build
```

## Camera Requirements
- **Resolution:** 1080p, 2K, 4K, or 8K recommended (use your camera's main HD stream, not a low-res sub-stream).
- **Codec:** **H.264** (universal) or **H.265 / HEVC** (lowest bandwidth & highest quality; plays natively in Safari, Chrome, and Edge).

## Still-Image / AllSky Cameras (No Bridge Required)

If you run **AllSky**, **Indi-AllSky**, or a script capturing periodic high-res sky photos, choose **Private Still Image Push** in **My Cameras** and upload frames directly via HTTPS:

```bash
curl -fsS -T /path/to/latest.jpg \
  -H "Authorization: Bearer skc_<your-token>" \
  "https://skycam.live/api/ingest/<your-camera-id>/snapshot.jpg"
```

## License
MIT — © 2026 [Betterself.ai](https://betterself.ai)
