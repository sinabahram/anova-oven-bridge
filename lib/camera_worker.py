#!/usr/bin/env python3
"""One-session receive-only WHEP worker using anonymous standard streams."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import signal
import sys
from io import BytesIO
from typing import Any
from urllib.parse import urljoin

import httpx
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription

ICE = ["stun:stun.cloudflare.com:3478", "stun:stun.l.google.com:19302"]


def emit(value: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


async def run() -> int:
    try:
        specification = json.loads(sys.stdin.readline())
        signed_url = specification["url"]
    except (KeyError, TypeError, json.JSONDecodeError):
        emit({"type": "error", "reason": "input_invalid"})
        return 2
    if not isinstance(signed_url, str) or not signed_url.startswith("https://"):
        emit({"type": "error", "reason": "input_invalid"})
        return 2

    peer = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[RTCIceServer(urls=ICE)]))
    track_ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()
    resource_url: str | None = None

    @peer.on("track")
    def on_track(track: object) -> None:
        if getattr(track, "kind", None) == "video" and not track_ready.done():
            track_ready.set_result(track)

    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    peer.addTransceiver("video", direction="recvonly")
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        try:
            offer = await peer.createOffer()
            await peer.setLocalDescription(offer)
            await asyncio.sleep(3.0)
            local = peer.localDescription
            if local is None:
                raise RuntimeError("offer_missing")
            response = await client.post(
                signed_url,
                content=local.sdp.encode("utf-8"),
                headers={"Content-Type": "application/sdp"},
            )
            if response.status_code == 403:
                emit({"type": "error", "reason": "subscription_required"})
                return 3
            if response.status_code != 201:
                emit({"type": "error", "reason": "whep_rejected"})
                return 4
            location = response.headers.get("Location")
            if location:
                resource_url = urljoin(signed_url, location)
            await peer.setRemoteDescription(RTCSessionDescription(sdp=response.text, type="answer"))
            track = await asyncio.wait_for(track_ready, timeout=20.0)
            emit({"type": "ready"})
            deadline = asyncio.get_running_loop().time() + 15 * 60
            while not stop.is_set() and asyncio.get_running_loop().time() < deadline:
                frame = await asyncio.wait_for(track.recv(), timeout=20.0)
                image = frame.to_image()
                output = BytesIO()
                image.save(output, format="JPEG", quality=85, optimize=True)
                emit(
                    {
                        "type": "frame",
                        "jpeg": base64.b64encode(output.getvalue()).decode("ascii"),
                        "width": int(frame.width),
                        "height": int(frame.height),
                    }
                )
        except (TimeoutError, httpx.HTTPError, RuntimeError):
            emit({"type": "error", "reason": "worker_failed"})
            return 5
        finally:
            await peer.close()
            if resource_url:
                with contextlib.suppress(httpx.HTTPError):
                    await client.delete(resource_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
