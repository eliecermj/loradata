"""Web: chat de los canales y mensajes directos, lista de nodos y estado de la conexión."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import base64
import binascii
import os
import re
import socket
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import AppConfig
from . import scan as netscan
from .radio import Radio, SendError
from .store import Store

log = logging.getLogger("loradata.web")
STATIC = Path(__file__).parent / "static"
CONV_RE = re.compile(r"^(ch|dm):\d+$")


class SendBody(BaseModel):
    conv: str = Field(pattern=CONV_RE.pattern)
    text: str = Field(min_length=1, max_length=1000)
    reply_id: int | None = None


class SettingsBody(BaseModel):
    host: str = Field(pattern=r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")   # IP o nombre del nodo
    port: int = Field(4403, ge=1, le=65535)
    home_lat: float | None = Field(None, ge=-90, le=90)
    home_lon: float | None = Field(None, ge=-180, le=180)


class ScanBody(BaseModel):
    port: int = Field(4403, ge=1, le=65535)


class ChannelBody(BaseModel):
    name: str = Field(min_length=1, max_length=11)
    key: Literal["random", "default", "none", "custom"] = "random"
    psk: str | None = None                      # base64, solo con key="custom"


class KeyBody(BaseModel):
    key: Literal["random", "default", "none", "custom"] = "custom"
    psk: str | None = None


def parse_psk(text: str) -> bytes | None:
    """Clave en base64 tal como la copian las apps: admite espacios y saltos de línea, la variante para URL
    (- y _) y que falte el relleno «=». Devuelve None si no es una clave válida (1, 16 o 32 bytes)."""
    t = re.sub(r"\s+", "", text or "").replace("-", "+").replace("_", "/").rstrip("=")
    if not t or not re.fullmatch(r"[A-Za-z0-9+/]+", t):
        return None
    try:
        psk = base64.b64decode(t + "=" * (-len(t) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None
    return psk if len(psk) in (1, 16, 32) else None


def _channel_key(key: str, text: str | None) -> bytes:
    if key == "random":
        return os.urandom(32)
    if key == "default":
        return b"\x01"
    if key == "none":
        return b""
    psk = parse_psk(text or "")
    if psk is None:
        log.warning("Clave de canal no válida (%d caracteres)", len(text or ""))
        raise HTTPException(422, "La clave debe ser base64 de 16 o 32 bytes (AES-128 o AES-256), "
                                 "como la que da «Copiar clave» en otro nodo")
    return psk


class OwnerBody(BaseModel):
    long_name: str
    short_name: str


class RoleBody(BaseModel):
    role: str


class FavoriteBody(BaseModel):
    favorite: bool


class PruneBody(BaseModel):
    max_age_s: int = Field(86400, ge=3600)


class ScreenBody(BaseModel):
    off: bool


class ReadBody(BaseModel):
    last_id: int = Field(ge=0)


def create_app(cfg: AppConfig, store: Store, radio: Radio, background: bool = True) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app):
        if background:
            await radio.start()
        yield
        if background:
            await radio.stop()

    app = FastAPI(title="LoraData", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    nets = [ipaddress.ip_network(n, strict=False) for n in cfg.web.allowed_networks]

    @app.middleware("http")
    async def only_local(request: Request, call_next):
        host = request.client.host if request.client else None
        try:
            ip = ipaddress.ip_address(host)
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            allowed = any(ip in n for n in nets)
        except (TypeError, ValueError):
            allowed = host == "testclient"
        if not allowed:
            log.warning("Petición rechazada desde %s (fuera de la red local)", host)
            return JSONResponse({"detail": "Solo accesible desde la red local"}, status_code=403)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    async def status():
        return {**radio.status(), **store.counts()}

    @app.get("/api/nodes")
    async def nodes():
        return store.nodes()

    @app.get("/api/channels")
    async def channels():
        try:
            return radio.channel_slots()
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/channels")
    async def add_channel(body: ChannelBody):
        name = body.name.strip()
        if not name or len(name.encode()) > 11:
            raise HTTPException(422, "El nombre admite como mucho 11 bytes (cada letra con tilde o ñ ocupa 2)")
        psk = _channel_key(body.key, body.psk)
        try:
            r = await radio.add_channel(name, psk)
        except SendError as e:
            raise HTTPException(409, str(e)) from None
        return {**r, "channels": radio.channel_slots()}

    @app.put("/api/channels/{index}/key")
    async def set_channel_key(index: int, body: KeyBody):
        if not 1 <= index <= 7:
            raise HTTPException(422, "La clave del canal principal (0) no se cambia desde aquí")
        psk = _channel_key(body.key, body.psk)
        try:
            await radio.set_channel_key(index, psk)
        except SendError as e:
            raise HTTPException(409, str(e)) from None
        return {"channels": radio.channel_slots()}

    @app.delete("/api/channels/{index}")
    async def remove_channel(index: int):
        if not 1 <= index <= 7:
            raise HTTPException(422, "El canal principal (0) no se puede quitar")
        try:
            await radio.remove_channel(index)
        except SendError as e:
            raise HTTPException(409, str(e)) from None
        return {"channels": radio.channel_slots()}

    @app.put("/api/nodes/{num}/favorite")
    async def favorite(num: int, body: FavoriteBody):
        if store.node(num) is None:
            raise HTTPException(404, "Nodo desconocido")
        try:
            return await radio.set_favorite(num, body.favorite)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/nodes/prune")
    async def prune_nodes(body: PruneBody):
        """Olvida los nodos que llevan más de `max_age_s` sin oírse (salvo este nodo, favoritos y los de los mensajes)."""
        keep = {radio.my_num} if radio.my_num is not None else set()
        deleted = store.prune_nodes(int(time.time()) - body.max_age_s, keep)
        log.info("Limpieza de nodos sin oír en %d h: %d borrados", body.max_age_s // 3600, deleted)
        radio.nodes_changed()
        return {"deleted": deleted, **store.counts()}

    @app.get("/api/conversations")
    async def conversations():
        return store.conversations()

    @app.get("/api/messages")
    async def messages(conv: str, before_id: int | None = None, limit: int = 100):
        if not CONV_RE.match(conv):
            raise HTTPException(400, "Conversación no válida")
        return store.messages(conv, before_id, max(1, min(limit, 500)))

    @app.post("/api/conversations/{conv}/read")
    async def mark_read(conv: str, body: ReadBody):
        if not CONV_RE.match(conv):
            raise HTTPException(400, "Conversación no válida")
        store.mark_read(conv, body.last_id)
        return {"ok": True}

    @app.post("/api/send")
    async def send(body: SendBody):
        try:
            return await radio.send_text(body.conv, body.text, body.reply_id)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/local")
    async def local():
        return radio.local_info()

    @app.post("/api/node/reboot")
    async def reboot():
        try:
            await radio.reboot()
        except SendError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    @app.post("/api/node/screen")
    async def screen(body: ScreenBody):
        try:
            return await radio.set_screen(body.off)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.put("/api/node/role")
    async def role(body: RoleBody):
        if body.role not in radio.ROLES_EDITABLE:
            raise HTTPException(422, "Rol no admitido")
        try:
            return await radio.set_role(body.role)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/nodes/{num}/traceroute")
    async def traceroute(num: int):
        if store.node(num) is None:
            raise HTTPException(404, "Nodo desconocido")
        try:
            return await radio.traceroute(num)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/nodes/{num}/userinfo")
    async def request_user_info(num: int):
        """Pide al nodo su información (con su clave pública) para poder mandarle mensajes privados cifrados."""
        if store.node(num) is None:
            raise HTTPException(404, "Nodo desconocido")
        try:
            return await radio.request_user_info(num)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/nodes/{num}/traceroute")
    async def last_traceroute(num: int):
        return radio.last_trace(num)

    @app.put("/api/node/owner")
    async def owner(body: OwnerBody):
        long_name, short_name = body.long_name.strip(), body.short_name.strip()
        if not long_name or len(long_name.encode()) > 39:
            raise HTTPException(422, "El nombre largo admite de 1 a 39 bytes (cada letra con tilde o ñ ocupa 2)")
        if not short_name or len(short_name.encode()) > 4:
            raise HTTPException(422, "El nombre corto admite de 1 a 4 bytes (cada letra con tilde o ñ ocupa 2)")
        try:
            return await radio.set_owner(long_name, short_name)
        except SendError as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/settings")
    async def get_settings():
        return radio.settings()

    @app.put("/api/settings")
    async def put_settings(body: SettingsBody):
        if (body.home_lat is None) != (body.home_lon is None):
            raise HTTPException(422, "Indica latitud y longitud, o deja las dos vacías")
        return await radio.apply_settings(body.model_dump())

    scan_lock = asyncio.Lock()

    @app.post("/api/scan")
    async def scan_nodes(body: ScanBody):
        """Busca nodos Meshtastic en la red local (tarda unos segundos)."""
        if scan_lock.locked():
            raise HTTPException(409, "Ya hay una búsqueda en marcha")
        async with scan_lock:
            host = radio.cfg.node.host
            ips = [host]
            with contextlib.suppress(OSError):
                ips = await asyncio.to_thread(lambda: [socket.gethostbyname(host)])
            nets = await asyncio.to_thread(netscan.local_networks, ips)
            # Al nodo conectado no se le saluda (le quitaríamos la conexión a LoraData): sus datos, de la base.
            skip = {}
            if radio.state == "connected" and radio.cfg.node.port == body.port and radio.my_num is not None:
                me = store.node(radio.my_num) or {}
                known = {k: me.get(k) for k in ("long_name", "short_name", "hw_model")}
                skip = {ip: {"num": radio.my_num, "id": me.get("id"), **known} for ip in ips}
            found = await netscan.scan(nets, body.port, skip)
            return {"networks": [str(n) for n in nets], "port": body.port, "nodes": found}

    @app.get("/api/events")
    async def events(request: Request):
        """Eventos en vivo (Server-Sent Events): status, message, node, nodes."""
        q = radio.subscribe()

        async def gen():
            try:
                yield "retry: 3000\n\n"
                yield f"event: status\ndata: {json.dumps({**radio.status(), **store.counts()})}\n\n"
                while True:
                    try:
                        kind, data = await asyncio.wait_for(q.get(), 20)
                    except TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            finally:
                radio.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
