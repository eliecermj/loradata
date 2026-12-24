"""Conexión con el nodo Meshtastic por la API TCP (puerto 4403).

La librería `meshtastic` trabaja con hilos y avisa por pypubsub; aquí se pasa todo al bucle de asyncio para
que la base de datos y la web solo se toquen desde un sitio. La conexión se vigila y se rehace sola si el nodo
se reinicia, cambia de WiFi o deja de enviar paquetes.

El nodo solo admite un cliente TCP a la vez: mientras LoraData esté conectado, la app del móvil por WiFi o el
cliente web del propio nodo le quitarán la conexión (y LoraData la recuperará al poco).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import socket
import time
from collections.abc import Callable
from typing import Any

from .config import AppConfig
from .store import BROADCAST, Store, conv_for

log = logging.getLogger("loradata.radio")

ROLES = {1: "primary", 2: "secondary"}


class SendError(Exception):
    """No se puede enviar (sin conexión, texto demasiado largo, canal inexistente…)."""


def node_id(num: int) -> str:
    return f"!{num:08x}"


def _hops(p: dict) -> int | None:
    start, limit = p.get("hopStart"), p.get("hopLimit")
    if start is None or limit is None:
        return None
    return max(0, int(start) - int(limit))


def _pos_fields(pos: dict) -> dict[str, Any]:
    """Campos de posición de un nodo. Sin coordenadas (o en 0,0) no se toca la posición guardada."""
    lat, lon = pos.get("latitude"), pos.get("longitude")
    if lat is None or lon is None or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
        return {}
    bits = pos.get("precisionBits")
    return {"lat": lat, "lon": lon, "alt": pos.get("altitude"), "pos_time": pos.get("time"),
            "pos_precision": int(bits) if bits else None}


def _preset_name(iface) -> str | None:
    """Nombre del preset de radio (LongFast, MediumFast…), que es el nombre del canal primario si no tiene otro."""
    try:
        from meshtastic.protobuf import config_pb2
        lora = iface.localNode.localConfig.lora
        if not lora.use_preset:
            return None
        name = config_pb2.Config.LoRaConfig.ModemPreset.Name(lora.modem_preset)
        return "".join(w.capitalize() for w in name.split("_"))
    except Exception:
        return None


def psk_kind(psk: bytes) -> str:
    """Tipo de cifrado de un canal según su clave: sin cifrar, la clave pública por defecto, o AES propia."""
    if not psk:
        return "none"
    if len(psk) == 1:
        return "default" if psk[0] == 1 else "simple"
    return "aes128" if len(psk) == 16 else "aes256" if len(psk) == 32 else "custom"


SCREEN_OFF_SECS = 1   # Meshtastic no tiene «apagar ya»: la pantalla se apaga 1 s después de cada aviso


TELEMETRY_KINDS = ("deviceMetrics", "localStats", "environmentMetrics", "powerMetrics", "airQualityMetrics",
                   "healthMetrics")


def _enum_name(enum, value) -> str | None:
    try:
        return enum.Name(value)
    except Exception:
        return None


def _radio_info(iface) -> dict[str, Any]:
    """Configuración de radio y del dispositivo que el nodo envía al conectar."""
    info: dict[str, Any] = {}
    try:
        from meshtastic.protobuf import config_pb2
        lc = iface.localNode.localConfig
        lora = lc.lora
        info.update(
            region=_enum_name(config_pb2.Config.LoRaConfig.RegionCode, lora.region),
            preset=_preset_name(iface) if lora.use_preset else "personalizado",
            tx_power=lora.tx_power or None, hop_limit=lora.hop_limit, tx_enabled=lora.tx_enabled,
            frequency_slot=lora.channel_num or None, override_frequency=lora.override_frequency or None,
            role=_enum_name(config_pb2.Config.DeviceConfig.Role, lc.device.role),
            screen_on_secs=int(lc.display.screen_on_secs),
            rebroadcast=_enum_name(config_pb2.Config.DeviceConfig.RebroadcastMode, lc.device.rebroadcast_mode),
        )
    except Exception:
        pass
    md = getattr(iface, "metadata", None)
    if md is not None:
        with contextlib.suppress(Exception):
            from meshtastic.protobuf import mesh_pb2
            info.update(hw_model=_enum_name(mesh_pb2.HardwareModel, md.hw_model), has_wifi=md.hasWifi,
                        has_bluetooth=md.hasBluetooth, firmware=md.firmware_version)
    return {k: v for k, v in info.items() if v is not None}


def _fetch_report(host: str, timeout: float = 5) -> dict | None:
    """Informe del servidor web del nodo (/json/report): batería, WiFi, memoria, ocupación del aire…"""
    import urllib.request
    with urllib.request.urlopen(f"http://{host}/json/report", timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return data.get("data") if isinstance(data, dict) else None


TRACE_TIMEOUT_S = 120      # sin respuesta en este tiempo, el traceroute se da por perdido
TRACE_MIN_GAP_S = 30       # el firmware limita los traceroute: uno cada 30 s como mucho
KEY_REQUEST_GAP_S = 60     # petición automática de la clave pública: como mucho una por nodo y minuto
UNK_SNR = -128             # SNR desconocido en un RouteDiscovery (viene en cuartos de dB)
REPORT_INTERVAL_S = 300     # informe web del nodo: cada 5 min (los nodos sin PSRAM van justos de memoria)
BATTERY_SAMPLE_S = 300       # una muestra de batería cada 5 min como mucho
BATTERY_WINDOW_S = 6 * 3600  # ritmo de descarga: últimas 6 h del tramo actual


def battery_estimate(rows: list[dict], now: float) -> dict[str, Any] | None:
    """Autonomía según cómo ha variado el % en el tramo actual (descargando, o cargando con USB).

    Se usa el % y no la capacidad de la batería, que el nodo no conoce. Hacen falta al menos 30 min y 2 puntos
    de variación para dar una cifra; el % de Meshtastic sale de la tensión, así que es una aproximación.
    """
    if not rows:
        return None
    last = rows[-1]
    ext = bool(last["ext"])
    seg = []
    for r in reversed(rows):                      # tramo actual: mismas condiciones que la última muestra
        if bool(r["ext"]) != ext:
            break
        seg.append(r)
    seg.reverse()
    pts = [r for r in seg if r["pct"] is not None and r["ts"] >= last["ts"] - BATTERY_WINDOW_S]
    state = "discharging" if not ext else ("full" if (last["pct"] or 0) >= 100 or last["pct"] is None else "charging")
    out: dict[str, Any] = {"state": state, "pct": last["pct"], "since": seg[0]["ts"], "hours": None, "rate": None}
    if state == "full" or len(pts) < 2:
        return out
    span_h = (pts[-1]["ts"] - pts[0]["ts"]) / 3600
    delta = pts[-1]["pct"] - pts[0]["pct"]
    if span_h < 0.5:
        return out
    if state == "discharging" and delta <= -2:
        rate = -delta / span_h
        out.update(rate=round(rate, 2), hours=round(pts[-1]["pct"] / rate, 1))
    elif state == "charging" and delta >= 2:
        rate = delta / span_h
        out.update(rate=round(rate, 2), hours=round((100 - pts[-1]["pct"]) / rate, 1))
    elif state == "discharging" and span_h >= 2 and delta > -2:
        out["slow"] = True                        # menos de 1 %/h: autonomía muy larga
    return out


KEEPALIVE_IDLE_S = 20      # sin tráfico este tiempo, el sistema empieza a sondear al nodo
KEEPALIVE_INTVL_S = 10     # entre sondeos
KEEPALIVE_CNT = 3          # sondeos sin respuesta para dar la conexión por muerta (≈ 50 s en total)


def tune_socket(sock: socket.socket) -> None:
    """Si el nodo se apaga o pierde el WiFi no cierra la conexión: sin esto el socket se queda «conectado»
    para siempre (o hasta idle_reconnect_s). Con TCP keepalive el sistema detecta en ≈ 50 s que el nodo no
    responde, recv() falla y la librería avisa de la conexión perdida."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "SIO_KEEPALIVE_VALS"):                       # Windows
        sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, KEEPALIVE_IDLE_S * 1000, KEEPALIVE_INTVL_S * 1000))
        return
    for opt, val in (("TCP_KEEPIDLE", KEEPALIVE_IDLE_S), ("TCP_KEEPALIVE", KEEPALIVE_IDLE_S),  # Linux / macOS
                     ("TCP_KEEPINTVL", KEEPALIVE_INTVL_S), ("TCP_KEEPCNT", KEEPALIVE_CNT)):
        if hasattr(socket, opt):
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
    if hasattr(socket, "TCP_USER_TIMEOUT"):                         # Linux: también si hay datos sin confirmar
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT,
                            (KEEPALIVE_IDLE_S + KEEPALIVE_INTVL_S * KEEPALIVE_CNT) * 1000)


def _default_factory(cfg: AppConfig) -> Callable[[], Any]:
    from meshtastic.tcp_interface import TCPInterface

    class KeepaliveTCPInterface(TCPInterface):
        def myConnect(self) -> None:           # también en las reconexiones internas de la librería
            super().myConnect()
            if self.socket is not None:
                with contextlib.suppress(OSError):
                    tune_socket(self.socket)

    def make():
        return KeepaliveTCPInterface(cfg.node.host, portNumber=cfg.node.port,
                                     timeout=int(cfg.node.connect_timeout_s))
    return make


class Radio:
    def __init__(self, cfg: AppConfig, store: Store, factory: Callable[[], Any] | None = None):
        self.cfg = cfg
        self.store = store
        self.factory = factory or _default_factory(cfg)
        self.iface: Any = None
        self.my_num: int | None = None
        self.channels: list[dict[str, Any]] = []
        self.firmware: str | None = None
        self.connected_since: float | None = None
        self.last_rx: float | None = None           # epoch del último paquete recibido
        self.last_error: str | None = None
        self.state = "stopped"                      # stopped / connecting / connected / waiting
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lost = asyncio.Event()
        self._wake = asyncio.Event()               # interrumpe la espera entre reintentos
        self._reconfigure = False
        self._fast_retry = False                   # reconexión pedida por nosotros: sin esperar
        self._report_task: asyncio.Task | None = None
        # telemetría del nodo local: por tipo (deviceMetrics, localStats…) con la hora de recepción en "_t"
        self.telemetry: dict[str, dict] = {}
        self.radio_info: dict[str, Any] = {}
        self.report: dict | None = None             # /json/report del servidor web del nodo
        self.report_at: float | None = None
        self._last_batt: tuple[float, bool] | None = None
        with contextlib.suppress(Exception):
            self.telemetry = json.loads(store.kv_get("telemetry") or "{}")
        self._task: asyncio.Task | None = None
        self._listeners: set[asyncio.Queue] = set()
        self._early_routing: dict[int, tuple[float, dict]] = {}  # confirmaciones que llegan antes de guardar el envío
        self.traces: dict[int, dict[str, Any]] = {}  # traceroutes por id de paquete (los últimos)
        self._last_trace_at = 0.0
        self._key_requests: dict[int, float] = {}  # última petición de información (clave pública) por nodo
        self._load_settings()
        # lo último conocido del nodo, para que la web lo muestre aunque no haya conexión
        with contextlib.suppress(Exception):
            self.channels = json.loads(store.kv_get("channels") or "[]")
            mn = store.kv_get("my_num")
            self.my_num = int(mn) if mn else None

    # ---- ciclo de vida -------------------------------------------------------------
    async def start(self) -> None:
        from pubsub import pub
        self._loop = asyncio.get_running_loop()
        pub.subscribe(self._on_receive, "meshtastic.receive")
        pub.subscribe(self._on_lost, "meshtastic.connection.lost")
        self._task = asyncio.create_task(self._supervise(), name="radio")
        self._report_task = asyncio.create_task(self._poll_report(), name="report")

    async def stop(self) -> None:
        if self._report_task:
            self._report_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._report_task
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._close()
        with contextlib.suppress(Exception):
            from pubsub import pub
            pub.unsubscribe(self._on_receive, "meshtastic.receive")
            pub.unsubscribe(self._on_lost, "meshtastic.connection.lost")
        self.state = "stopped"

    async def _close(self) -> None:
        iface, self.iface = self.iface, None
        if iface is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(iface.close), 15)
        if self.connected_since:
            self.connected_since = None
            self._emit("status", self.status())

    async def _supervise(self) -> None:
        delay = self.cfg.node.retry_min_s
        while True:
            self.state = "connecting"
            self._emit("status", self.status())
            log.info("Conectando con el nodo %s:%s…", self.cfg.node.host, self.cfg.node.port)
            self._lost.clear()
            try:
                iface = await asyncio.to_thread(self.factory)
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                log.warning("No se puede conectar con el nodo: %s. Reintento en %.0f s", self.last_error, delay)
            else:
                self.iface = iface
                self.last_error = None
                self._on_connected(iface)
                delay = self.cfg.node.retry_min_s
                await self._watch()
                await self._close()
            self.state = "waiting"
            self._emit("status", self.status())
            if self._fast_retry:
                self._fast_retry = False
                delay = self.cfg.node.retry_min_s
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
                delay = self.cfg.node.retry_min_s       # cambio de ajustes: reintento inmediato
            except TimeoutError:
                delay = min(delay * 2, self.cfg.node.retry_max_s)

    async def _watch(self) -> None:
        """Espera a que se pierda la conexión o a que el nodo deje de enviar paquetes."""
        idle = self.cfg.node.idle_reconnect_s
        while True:
            try:
                await asyncio.wait_for(self._lost.wait(), 30)
                if self._reconfigure:
                    self._reconfigure = False
                    log.info("Se rehace la conexión con el nodo")
                else:
                    self.last_error = "el nodo cerró la conexión"
                    log.warning("Conexión con el nodo perdida")
                return
            except TimeoutError:
                pass
            self._emit("status", self.status())      # la web ve avanzar «último paquete» y los totales
            if self.last_rx and time.time() - self.last_rx > idle:
                self.last_error = f"sin paquetes desde hace {idle:.0f} s"
                log.warning("Sin paquetes del nodo desde hace %.0f s: se reconecta", idle)
                return

    def _on_connected(self, iface) -> None:
        self.state = "connected"
        self.connected_since = self.last_rx = time.time()
        prev = self.my_num
        self.my_num = iface.myInfo.my_node_num if iface.myInfo else None
        if prev is not None and self.my_num is not None and prev != self.my_num:
            # otro dispositivo: la telemetría y el historial de batería del anterior ya no valen
            log.info("Nodo distinto (%s → %s): se borra la telemetría del anterior", node_id(prev), node_id(self.my_num))
            self.telemetry, self.report, self.report_at, self._last_batt = {}, None, None, None
            self.store.kv_set("telemetry", "{}")
            self.store.clear_battery()
        self.firmware = getattr(getattr(iface, "metadata", None), "firmware_version", None) or None
        self._read_channels(iface)
        self.radio_info = _radio_info(iface)
        mine = next((i for i in (iface.nodes or {}).values() if i.get("num") == self.my_num), None)
        if mine and mine.get("deviceMetrics") and "deviceMetrics" not in self.telemetry:
            self.telemetry["deviceMetrics"] = {**mine["deviceMetrics"], "_t": mine.get("lastHeard") or time.time()}
        if self.my_num is not None:
            self.store.kv_set("my_num", str(self.my_num))
        n = 0
        favs = set()
        for info in (iface.nodes or {}).values():
            self._update_node_from_db(info)
            n += 1
            if info.get("isFavorite") and info.get("num") is not None:
                favs.add(int(info["num"]))
        if n:                                     # los favoritos son los del nodo: se quitan los que ya no lo son
            self.store.set_favorites(favs)
        me = self.store.node(self.my_num) if self.my_num is not None else None
        log.info("Conectado con %s (%s, firmware %s): %d canales, %d nodos conocidos",
                 (me or {}).get("long_name") or "?", node_id(self.my_num or 0), self.firmware,
                 len(self.channels), n)
        self._emit("status", self.status())
        self._emit("nodes", None)

    def _update_node_from_db(self, info: dict) -> None:
        num = info.get("num")
        if num is None:
            return
        user = info.get("user") or {}
        pos = info.get("position") or {}
        dm = info.get("deviceMetrics") or {}
        self.store.upsert_node(
            int(num), id=user.get("id") or node_id(int(num)), long_name=user.get("longName"),
            short_name=user.get("shortName"), hw_model=user.get("hwModel"), role=user.get("role"),
            has_key=1 if user.get("publicKey") else None,
            **_pos_fields(pos),
            battery=dm.get("batteryLevel"), voltage=dm.get("voltage"), ch_util=dm.get("channelUtilization"),
            air_util=dm.get("airUtilTx"), uptime=dm.get("uptimeSeconds"),
            snr=info.get("snr"), hops=info.get("hopsAway"), last_heard=info.get("lastHeard"))

    # ---- eventos desde los hilos de la librería -----------------------------------
    def _on_receive(self, packet, interface=None) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._safe_handle, packet)

    def _on_lost(self, interface=None) -> None:
        if interface is not None and interface is not self.iface:
            return   # aviso de una conexión anterior ya cerrada
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._lost.set)

    def _safe_handle(self, packet: dict) -> None:
        try:
            self.handle_packet(packet)
        except Exception:
            log.exception("Error procesando un paquete")

    # ---- paquetes ------------------------------------------------------------------
    def handle_packet(self, p: dict) -> None:
        now = time.time()
        self.last_rx = now
        frm = p.get("from")
        if frm is None:
            return
        frm = int(frm)
        to = int(p.get("to", BROADCAST))
        d = p.get("decoded") or {}
        port = d.get("portnum")
        heard = int(p.get("rxTime") or now)
        hops = _hops(p)
        fields: dict[str, Any] = {"id": node_id(frm), "last_heard": heard}
        if not p.get("viaMqtt"):
            fields.update(snr=p.get("rxSnr"), rssi=p.get("rxRssi"), hops=hops)

        if port == "NODEINFO_APP":
            u = d.get("user") or {}
            fields.update(long_name=u.get("longName"), short_name=u.get("shortName"), hw_model=u.get("hwModel"),
                          role=u.get("role"), has_key=1 if u.get("publicKey") else None)
        elif port == "POSITION_APP":
            pos = d.get("position") or {}
            fields.update(_pos_fields(pos))
        elif port == "TELEMETRY_APP":
            tel = d.get("telemetry") or {}
            if frm == self.my_num:
                self._local_telemetry(tel, heard)
            dm = tel.get("deviceMetrics") or {}
            fields.update(battery=dm.get("batteryLevel"), voltage=dm.get("voltage"),
                          ch_util=dm.get("channelUtilization"), air_util=dm.get("airUtilTx"),
                          uptime=dm.get("uptimeSeconds"))
        if frm != self.my_num or port in ("NODEINFO_APP", "POSITION_APP", "TELEMETRY_APP"):
            self.store.upsert_node(frm, **fields)
            self._emit("node", self.store.node(frm))
            if frm == self.my_num and port == "POSITION_APP":
                self._emit("status", self.status())   # cambia la posición desde la que se miden las distancias

        if port == "TEXT_MESSAGE_APP" and d.get("text") is not None:
            self._on_text(p, frm, to, d, hops)
        elif port == "TRACEROUTE_APP" and d.get("requestId") is not None:
            self._on_trace(p, frm, to, d)
        elif port == "ROUTING_APP" and d.get("requestId") is not None:
            if int(d["requestId"]) in self.traces:
                self._on_trace_routing(int(d["requestId"]), frm, d)
            else:
                self._on_routing(p, frm, d)

    def _on_text(self, p: dict, frm: int, to: int, d: dict, hops: int | None) -> None:
        ch = int(p.get("channel") or 0)
        row = self.store.add_message(
            packet_id=p.get("id"), ts=int(p.get("rxTime") or time.time()), from_num=frm, to_num=to, channel=ch,
            conv=conv_for(frm, to, ch, self.my_num), direction="in", text=d["text"],
            snr=p.get("rxSnr"), rssi=p.get("rxRssi"), hops=hops, reply_id=d.get("replyId"),
            emoji=1 if d.get("emoji") else None, via_mqtt=1 if p.get("viaMqtt") else None)
        if row:
            log.info("Mensaje en %s de %s: %s", row["conv"], node_id(frm), " ".join(row["text"].split())[:80])
            self._emit("message", row)

    def _on_routing(self, p: dict, frm: int, d: dict) -> None:
        req = int(d["requestId"])
        msg = self.store.outgoing(req, self.my_num)
        if msg is None:
            self._early_routing[req] = (time.time(), p)
            cutoff = time.time() - 120
            for k in [k for k, (t, _) in self._early_routing.items() if t < cutoff]:
                del self._early_routing[k]
            return
        self._apply_routing(msg, frm, d)

    def _apply_routing(self, msg: dict, frm: int, d: dict) -> None:
        reason = (d.get("routing") or {}).get("errorReason", "NONE")
        if msg["status"] == "delivered":
            return
        if reason == "NONE":
            if msg["to_num"] != BROADCAST and frm == msg["to_num"]:
                status, err = "delivered", None    # confirmación del destinatario
            else:
                if msg["status"] == "relayed":
                    return
                status, err = "relayed", None      # otro nodo lo ha repetido (o lo ha aceptado nuestro nodo)
        else:
            status, err = "failed", reason
        row = self.store.set_status(msg["id"], status, err)
        self._emit("message", row)
        if err == "PKI_SEND_FAIL_PUBLIC_KEY" and msg["to_num"] != BROADCAST:
            self._on_missing_key(int(msg["to_num"]))

    def _on_missing_key(self, num: int) -> None:
        """El nodo no tiene la clave pública del destino (la borró al llenarse su memoria de 250 nodos): se anota
        y se le pide su información, como hacen las apps; con la respuesta el nodo recupera la clave."""
        self.store.upsert_node(num, has_key=0)
        self._emit("node", self.store.node(num))
        if time.time() - self._key_requests.get(num, 0) < KEY_REQUEST_GAP_S:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:                       # sin bucle (llamada síncrona): solo se anota
            return
        task = loop.create_task(self.request_user_info(num))
        task.add_done_callback(lambda t: t.cancelled() or (t.exception() and log.warning(
            "No se pudo pedir la clave a %s: %s", node_id(num), t.exception())))

    async def request_user_info(self, num: int) -> dict[str, Any]:
        """Envía nuestra ficha (NODEINFO) al nodo pidiendo respuesta: contesta con la suya, que trae su clave pública."""
        if num in (BROADCAST, self.my_num):
            raise SendError("Destino no válido")
        self._key_requests[num] = time.time()
        await self._ensure_fresh()
        iface = self.iface
        from google.protobuf import json_format
        from meshtastic.protobuf import mesh_pb2, portnums_pb2

        me = ((getattr(iface, "nodesByNum", None) or {}).get(self.my_num) or {}).get("user")
        if not me:
            raise SendError("Todavía no se conoce la ficha de este nodo")
        try:
            user = json_format.ParseDict(me, mesh_pb2.User(), ignore_unknown_fields=True)
        except json_format.ParseError as e:
            raise SendError(f"No se pudo preparar la ficha del nodo: {e}") from e
        try:
            await asyncio.to_thread(
                iface.sendData, user.SerializeToString(), destinationId=num,
                portNum=portnums_pb2.PortNum.NODEINFO_APP, wantResponse=True, channelIndex=0,
                hopLimit=self.cfg.messages.hop_limit)
        except Exception as e:
            raise SendError(f"El nodo no ha aceptado la petición: {e}") from e
        log.info("Pedida la información (clave pública) a %s", node_id(num))
        return {"requested": True, "num": num}

    # ---- envío ---------------------------------------------------------------------
    async def send_text(self, conv: str, text: str, reply_id: int | None = None) -> dict:
        text = (text or "").strip()
        if not text:
            raise SendError("El mensaje está vacío")
        n = len(text.encode("utf-8"))
        if n > self.cfg.messages.max_bytes:
            raise SendError(f"El mensaje ocupa {n} bytes; el máximo es {self.cfg.messages.max_bytes}")
        kind, _, val = conv.partition(":")
        try:
            num = int(val)
        except ValueError:
            raise SendError(f"Conversación no válida: {conv}") from None
        if kind == "ch":
            if num not in {c["index"] for c in self.channels}:
                raise SendError(f"El canal {num} no existe en el nodo")
            dest, ch = BROADCAST, num
        elif kind == "dm":
            if num in (BROADCAST, self.my_num):
                raise SendError("Destino no válido")
            dest, ch = num, 0
        else:
            raise SendError(f"Conversación no válida: {conv}")
        await self._ensure_fresh()
        iface = self.iface
        try:
            pkt = await asyncio.to_thread(
                iface.sendText, text, destinationId=dest, wantAck=self.cfg.messages.want_ack, channelIndex=ch,
                replyId=reply_id, hopLimit=self.cfg.messages.hop_limit)
        except Exception as e:
            log.warning("Error enviando a %s: %s", conv, e)
            raise SendError(f"El nodo no ha aceptado el mensaje: {e}") from e
        row = self.store.add_message(
            packet_id=int(pkt.id), ts=int(time.time()), from_num=self.my_num or 0, to_num=dest, channel=ch,
            conv=conv, direction="out", text=text, status="pending" if self.cfg.messages.want_ack else "relayed",
            reply_id=reply_id)
        log.info("Enviado a %s (paquete %s): %s", conv, pkt.id, " ".join(text.split())[:80])
        self._emit("message", row)
        early = self._early_routing.pop(int(pkt.id), None)
        if early:
            ep = early[1]
            self._apply_routing(row, int(ep.get("from", 0)), ep.get("decoded") or {})
            row = self.store.outgoing(int(pkt.id), self.my_num) or row
        return row

    # ---- traceroute -----------------------------------------------------------------
    async def traceroute(self, num: int) -> dict[str, Any]:
        """Pide la ruta hasta un nodo. Vuelve enseguida; el resultado llega después como evento «trace»."""
        if num in (BROADCAST, self.my_num):
            raise SendError("Destino no válido")
        wait = TRACE_MIN_GAP_S - (time.time() - self._last_trace_at)
        if wait > 0:
            raise SendError(f"El nodo solo admite un traceroute cada {TRACE_MIN_GAP_S} s: espera {wait:.0f} s")
        await self._ensure_fresh()
        from meshtastic.protobuf import mesh_pb2, portnums_pb2
        try:
            pkt = await asyncio.to_thread(
                self.iface.sendData, mesh_pb2.RouteDiscovery(), destinationId=num,
                portNum=portnums_pb2.PortNum.TRACEROUTE_APP, wantResponse=True,
                hopLimit=self.cfg.messages.hop_limit)
        except Exception as e:
            raise SendError(f"El nodo no ha aceptado el traceroute: {e}") from e
        self._last_trace_at = now = time.time()
        tr = {"id": int(pkt.id), "num": num, "started": now, "status": "pending"}
        self.traces[tr["id"]] = tr
        for k in sorted(self.traces)[:-50]:           # solo se guardan los últimos
            if self.traces[k]["status"] != "pending":
                del self.traces[k]
        if self._loop:
            self._loop.call_later(TRACE_TIMEOUT_S, self._trace_timeout, tr["id"])
        log.info("Traceroute a %s (paquete %s)", node_id(num), tr["id"])
        self._emit("trace", tr)
        return tr

    def last_trace(self, num: int) -> dict[str, Any] | None:
        return max((t for t in self.traces.values() if t["num"] == num), key=lambda t: t["started"], default=None)

    def _hop(self, num: int, snr: int | None) -> dict[str, Any]:
        n = self.store.node(num) if num != BROADCAST else None
        return {"num": num, "id": None if num == BROADCAST else node_id(num),
                "name": (n or {}).get("long_name") or (n or {}).get("short_name"),
                "snr": None if snr is None or snr == UNK_SNR else snr / 4}

    def _path(self, start: int, route: list, end: int, snrs: list) -> list[dict[str, Any]]:
        """[origen, saltos…, destino]; el SNR de cada uno es con el que oyó al anterior."""
        snrs = snrs if len(snrs) == len(route) + 1 else [None] * (len(route) + 1)
        return [self._hop(start, None)] + [self._hop(int(r), s) for r, s in zip([*route, end], snrs)]

    def _on_trace(self, p: dict, frm: int, to: int, d: dict) -> None:
        tr = self.traces.get(int(d["requestId"]))
        if tr is None or to != self.my_num or frm != tr["num"]:
            return
        rd = d.get("traceroute") or {}
        towards = self._path(self.my_num, rd.get("route") or [], frm, rd.get("snrTowards") or [])
        back = None
        if p.get("hopStart") is not None and rd.get("snrBack"):
            back = self._path(frm, rd.get("routeBack") or [], self.my_num, rd.get("snrBack") or [])
        tr.update(status="done", towards=towards, back=back, elapsed=round(time.time() - tr["started"], 1),
                  rx_snr=p.get("rxSnr"), rx_rssi=p.get("rxRssi"), via_mqtt=bool(p.get("viaMqtt")))
        log.info("Traceroute a %s: %d saltos de ida%s", node_id(frm), len(towards) - 2,
                 f", {len(back) - 2} de vuelta" if back else "")
        self._emit("trace", tr)

    def _on_trace_routing(self, req: int, frm: int, d: dict) -> None:
        tr = self.traces[req]
        reason = (d.get("routing") or {}).get("errorReason", "NONE")
        if reason != "NONE" and tr["status"] == "pending":
            tr.update(status="failed", error=reason, elapsed=round(time.time() - tr["started"], 1))
            log.info("Traceroute a %s fallido: %s", node_id(tr["num"]), reason)
            self._emit("trace", tr)

    def _trace_timeout(self, req: int) -> None:
        tr = self.traces.get(req)
        if tr and tr["status"] == "pending":
            tr.update(status="timeout", elapsed=TRACE_TIMEOUT_S)
            self._emit("trace", tr)

    # ---- estado y eventos para la web ---------------------------------------------
    def status(self) -> dict[str, Any]:
        me = self.store.node(self.my_num) if self.my_num is not None else None
        return {
            "state": self.state, "connected": self.state == "connected",
            "host": self.cfg.node.host, "port": self.cfg.node.port,
            "since": self.connected_since, "last_rx": self.last_rx, "error": self.last_error,
            "firmware": self.firmware, "role": self.radio_info.get("role"), "channels": self.channels, "home": self.home(me), **self.store.counts(), "max_bytes": self.cfg.messages.max_bytes,
            "me": {"num": self.my_num, "id": node_id(self.my_num) if self.my_num is not None else None,
                   "long_name": (me or {}).get("long_name"), "short_name": (me or {}).get("short_name")},
        }

    # ---- telemetría y acciones sobre el nodo local -----------------------------------
    def _local_telemetry(self, tel: dict, heard: float) -> None:
        changed = False
        for kind in TELEMETRY_KINDS:
            val = tel.get(kind)
            if isinstance(val, dict) and val:
                self.telemetry[kind] = {k: v for k, v in val.items() if k != "raw"} | {"_t": heard}
                changed = True
        dm = tel.get("deviceMetrics") or {}
        if dm.get("batteryLevel") is not None:
            lvl = dm["batteryLevel"]
            mv = int(dm["voltage"] * 1000) if dm.get("voltage") else None
            self._battery_sample(None if lvl > 100 else lvl, mv, lvl > 100, heard)
        if changed:
            self.store.kv_set("telemetry", json.dumps(self.telemetry))
            self._emit("local", self.local_info())

    async def _poll_report(self) -> None:
        """Lee cada minuto el informe web del nodo. No usa la conexión TCP, así que no la interrumpe."""
        while True:
            if self.state == "connected":
                try:
                    rep = await asyncio.to_thread(_fetch_report, self.cfg.node.host)
                except Exception:
                    rep = None    # el nodo puede no tener el servidor web activo
                if rep is not None:
                    self.report, self.report_at = rep, time.time()
                    pw = rep.get("power") or {}
                    if pw.get("battery_percent") is not None and str(pw.get("has_battery")).lower() != "false":
                        yes = lambda v: str(v).lower() == "true"
                        self._battery_sample(pw["battery_percent"], pw.get("battery_voltage_mv"),
                                             yes(pw.get("is_charging")) or yes(pw.get("has_usb")), self.report_at)
                    self._emit("local", self.local_info())
            await asyncio.sleep(REPORT_INTERVAL_S)

    def _battery_sample(self, pct, mv, ext: bool, ts: float) -> None:
        last = self._last_batt
        if last and ts - last[0] < BATTERY_SAMPLE_S and last[1] == ext:
            return
        self._last_batt = (ts, ext)
        self.store.add_battery(int(ts), pct, mv, ext)

    def local_info(self) -> dict[str, Any]:
        return {"telemetry": self.telemetry, "radio": self.radio_info, "report": self.report,
                "report_at": self.report_at, "screen_off_secs": SCREEN_OFF_SECS,
                "battery": battery_estimate(self.store.battery_since(int(time.time()) - 2 * 86400), time.time())}

    async def _ensure_fresh(self) -> None:
        """Antes de escribir al nodo: si lleva tiempo callado, la conexión puede estar muerta sin saberlo
        (al escribir en ella la orden se pierde). En ese caso se reconecta y se espera a tenerla de nuevo."""
        if self.iface is None or self.state != "connected":
            raise SendError("No hay conexión con el nodo")
        if self.last_rx and time.time() - self.last_rx <= self.cfg.node.stale_before_write_s:
            return
        log.info("El nodo lleva %.0f s sin enviar nada: se reconecta antes de escribir",
                 time.time() - (self.last_rx or 0))
        old = self.iface
        self._reconfigure = True
        self._fast_retry = True
        self._lost.set()
        deadline = time.time() + self.cfg.node.connect_timeout_s + 15
        while time.time() < deadline:
            await asyncio.sleep(0.2)
            if self.iface is not None and self.iface is not old and self.state == "connected":
                return
        raise SendError("El nodo no responde: no se ha podido rehacer la conexión")

    async def set_screen(self, off: bool) -> dict[str, Any]:
        """Deja la pantalla apagada (se enciende solo 1 s) o restaura el tiempo que tenía antes."""
        await self._ensure_fresh()
        node = self.iface.localNode
        display = node.localConfig.display
        current = int(display.screen_on_secs)
        if off:
            if current != SCREEN_OFF_SECS:
                self.store.kv_set("screen_on_secs_before", str(current))
            new = SCREEN_OFF_SECS
        else:
            prev = int(self.store.kv_get("screen_on_secs_before") or 0)
            new = prev if prev != SCREEN_OFF_SECS else 0       # 0 = valor por defecto del nodo (1 min)
        log.warning("Pantalla del nodo: %s (screen_on_secs %s → %s)", "apagada" if off else "normal", current, new)
        display.screen_on_secs = new
        try:
            await asyncio.wait_for(asyncio.to_thread(node.writeConfig, "display"), 30)
        except Exception as e:
            display.screen_on_secs = current
            raise SendError(f"El nodo no ha aceptado el cambio: {e}") from e
        self.radio_info["screen_on_secs"] = new
        self._emit("local", self.local_info())
        return self.local_info()

    # ---- rol del nodo ------------------------------------------------------------------
    ROLES_EDITABLE = ("CLIENT", "CLIENT_MUTE", "CLIENT_BASE", "CLIENT_HIDDEN", "ROUTER_LATE", "ROUTER",
                      "TRACKER", "SENSOR")

    async def set_role(self, role: str) -> dict[str, Any]:
        """Cambia el rol del nodo (Config.DeviceConfig.role). El nodo se reinicia para aplicarlo."""
        from meshtastic.protobuf import config_pb2
        await self._ensure_fresh()
        node = self.iface.localNode
        device = node.localConfig.device
        current = _enum_name(config_pb2.Config.DeviceConfig.Role, device.role)
        if role == current:
            return self.local_info()
        old = device.role
        device.role = config_pb2.Config.DeviceConfig.Role.Value(role)
        log.warning("Rol del nodo: %s → %s (el nodo se reinicia)", current, role)
        try:
            await asyncio.wait_for(asyncio.to_thread(node.writeConfig, "device"), 30)
        except Exception as e:
            device.role = old
            raise SendError(f"El nodo no ha aceptado el cambio de rol: {e}") from e
        self.radio_info["role"] = role
        self._emit("local", self.local_info())
        self._emit("status", self.status())
        return self.local_info()

    async def set_owner(self, long_name: str, short_name: str) -> dict[str, Any]:
        """Cambia el nombre largo y el corto del nodo. No hace falta reiniciarlo: los anuncia en su próxima
        NodeInfo y los demás lo verán con el nombre nuevo según la vayan oyendo."""
        await self._ensure_fresh()
        if self.my_num is None:
            raise SendError("No se conoce el número del nodo")
        node = self.iface.localNode
        try:
            await asyncio.wait_for(asyncio.to_thread(node.setOwner, long_name, short_name), 30)
        except BaseException as e:                       # setOwner llama a sys.exit si algo no le gusta
            if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
                raise
            raise SendError(f"El nodo no ha aceptado el cambio de nombre: {e}") from e
        mine = next((i for i in (self.iface.nodes or {}).values() if i.get("num") == self.my_num), None)
        if mine is not None:
            mine.setdefault("user", {}).update(longName=long_name, shortName=short_name)
        self.store.upsert_node(self.my_num, long_name=long_name, short_name=short_name)
        log.warning("Nombre del nodo cambiado a «%s» (%s)", long_name, short_name)
        self._emit("node", self.store.node(self.my_num))
        self._emit("status", self.status())
        return self.status()["me"]

    # ---- favoritos -------------------------------------------------------------------
    async def set_favorite(self, num: int, favorite: bool) -> dict[str, Any]:
        """Marca o desmarca un nodo como favorito en el propio nodo, que es donde tiene efecto: el firmware no lo
        borra nunca de su memoria y, con el rol CLIENT_BASE, reenvía sus paquetes como un router tardío."""
        await self._ensure_fresh()
        iface = self.iface
        if num == self.my_num:
            raise SendError("Este nodo no puede ser favorito de sí mismo")
        info = (getattr(iface, "nodesByNum", None) or {}).get(num)
        if info is None:
            raise SendError("Ese nodo ya no está en la memoria del nodo (guarda 250 y borra los más antiguos). "
                            "Podrás marcarlo en cuanto se vuelva a oír.")
        node = iface.localNode
        try:
            await asyncio.wait_for(asyncio.to_thread(node.setFavorite if favorite else node.removeFavorite, num), 30)
        except Exception as e:
            raise SendError(f"El nodo no ha aceptado el cambio: {e}") from e
        info["isFavorite"] = favorite
        self.store.upsert_node(num, favorite=1 if favorite else 0)
        log.warning("Nodo %s %s favoritos", node_id(num), "añadido a" if favorite else "quitado de")
        row = self.store.node(num)
        self._emit("node", row)
        return row

    # ---- canales del nodo -------------------------------------------------------------
    def _read_channels(self, iface) -> None:
        """Canales activos del nodo, tal como los usa el chat (índice, nombre y rol)."""
        preset = _preset_name(iface)
        chans = []
        for ch in getattr(iface.localNode, "channels", None) or []:
            role = ROLES.get(int(ch.role))
            if not role:
                continue
            name = ch.settings.name or (preset if role == "primary" else "") or f"Canal {ch.index}"
            chans.append({"index": int(ch.index), "name": name, "role": role})
        self.channels = chans
        self.store.kv_set("channels", json.dumps(chans, ensure_ascii=False))

    def channel_slots(self) -> list[dict[str, Any]]:
        """Los 8 huecos de canal del nodo, con el tipo de cifrado y la clave (base64) de los activos."""
        if self.iface is None or self.state != "connected":
            raise SendError("No hay conexión con el nodo")
        preset = _preset_name(self.iface)
        out = []
        for ch in self.iface.localNode.channels or []:
            role = ROLES.get(int(ch.role))
            psk = bytes(ch.settings.psk)
            out.append({
                "index": int(ch.index), "role": role or "disabled",
                "name": ch.settings.name or (preset if role == "primary" else "") or "",
                "crypto": None if not role else psk_kind(psk),
                "psk": base64.b64encode(psk).decode() if role else None,
            })
        return out

    async def add_channel(self, name: str, psk: bytes) -> dict[str, Any]:
        """Añade un canal secundario en un hueco libre. Se prefiere un hueco sin mensajes guardados, para que el
        canal nuevo no herede el historial de uno que se quitó."""
        await self._ensure_fresh()
        node = self.iface.localNode
        names = {c.settings.name.lower() for c in node.channels if int(c.role) and c.settings.name}
        if name.lower() in names:
            raise SendError(f"Ya hay un canal llamado «{name}»: para ponerle otra clave usa «Cambiar clave» en su fila")
        free = [c for c in node.channels if int(c.role) == 0 and int(c.index) > 0]
        if not free:
            raise SendError("El nodo ya tiene los 8 canales ocupados: quita uno antes")
        used = self.store.channels_with_messages()
        ch = next((c for c in free if int(c.index) not in used), free[0])
        idx = int(ch.index)
        from meshtastic.protobuf import channel_pb2
        before = ch.SerializeToString()
        ch.role = channel_pb2.Channel.Role.SECONDARY
        ch.settings.Clear()
        ch.settings.name = name
        ch.settings.psk = psk
        await self._write_channel(node, idx, before)
        log.warning("Canal añadido en el nodo: %s «%s» (%s)", idx, name, psk_kind(psk))
        return {"index": idx}

    async def set_channel_key(self, idx: int, psk: bytes) -> None:
        """Cambia la clave de un canal secundario sin tocar su nombre ni su hueco (sus mensajes siguen ahí)."""
        await self._ensure_fresh()
        node = self.iface.localNode
        ch = node.getChannelByChannelIndex(idx)
        if ch is None or int(ch.role) == 0:
            raise SendError("Ese canal no existe")
        if ROLES.get(int(ch.role)) == "primary":
            raise SendError("La clave del canal principal no se cambia desde aquí")
        if bytes(ch.settings.psk) == psk:
            return
        before = ch.SerializeToString()
        ch.settings.psk = psk
        await self._write_channel(node, idx, before)
        log.warning("Clave cambiada en el canal %s «%s» (%s)", idx, ch.settings.name, psk_kind(psk))

    async def remove_channel(self, idx: int) -> None:
        """Quita un canal secundario. Se desactiva en su sitio, sin mover los demás: así los mensajes guardados
        de cada canal siguen en su conversación."""
        await self._ensure_fresh()
        node = self.iface.localNode
        ch = node.getChannelByChannelIndex(idx)
        if ch is None or int(ch.role) == 0:
            raise SendError("Ese canal no existe")
        if ROLES.get(int(ch.role)) == "primary":
            raise SendError("El canal principal no se puede quitar")
        name = ch.settings.name
        before = ch.SerializeToString()
        ch.role = 0
        ch.settings.Clear()
        await self._write_channel(node, idx, before)
        log.warning("Canal quitado del nodo: %s «%s»", idx, name)

    async def _write_channel(self, node, idx: int, before: bytes) -> None:
        ch = node.channels[idx]
        try:
            await asyncio.wait_for(asyncio.to_thread(node.writeChannel, idx, node._getAdminChannelIndex()), 30)
        except Exception as e:
            ch.ParseFromString(before)                  # se deja como estaba
            raise SendError(f"El nodo no ha aceptado el cambio de canal: {e}") from e
        self._read_channels(self.iface)
        self._emit("status", self.status())

    async def reboot(self, seconds: int = 5) -> None:
        await self._ensure_fresh()
        iface = self.iface
        log.warning("Reinicio del nodo solicitado desde la web (en %d s)", seconds)
        try:
            await asyncio.wait_for(asyncio.to_thread(iface.localNode.reboot, seconds), 30)
        except Exception as e:
            raise SendError(f"El nodo no ha aceptado la orden de reinicio: {e}") from e

    # ---- ajustes editables desde la web (se guardan en la base de datos) -----------
    SETTINGS = ("host", "port", "home_lat", "home_lon")

    def _load_settings(self) -> None:
        with contextlib.suppress(Exception):
            saved = json.loads(self.store.kv_get("settings") or "{}")
            for k in self.SETTINGS:
                if k in saved:
                    setattr(self.cfg.node, k, saved[k])

    def settings(self) -> dict[str, Any]:
        return {k: getattr(self.cfg.node, k) for k in self.SETTINGS}

    async def apply_settings(self, new: dict[str, Any]) -> dict[str, Any]:
        """Guarda los ajustes y, si cambia el nodo, se reconecta a la nueva dirección."""
        old = self.settings()
        for k in self.SETTINGS:
            if k in new:
                setattr(self.cfg.node, k, new[k])
        cur = self.settings()
        self.store.kv_set("settings", json.dumps(cur))
        log.info("Ajustes guardados: nodo %s:%s, posición de referencia %s, %s",
                 cur["host"], cur["port"], cur["home_lat"], cur["home_lon"])
        if (old["host"], old["port"]) != (cur["host"], cur["port"]):
            self.last_error = None
            if self.state == "connected":
                self._reconfigure = True
                self._fast_retry = True
                self._lost.set()                       # _watch cierra la conexión y se reconecta
            self._wake.set()
        self._emit("status", self.status())
        return cur

    def home(self, me: dict | None = None) -> dict[str, Any] | None:
        """Posición desde la que se miden las distancias: la del nodo local o, si no tiene, la de config.yaml."""
        if me is None and self.my_num is not None:
            me = self.store.node(self.my_num)
        if me and me.get("lat") is not None and me.get("lon") is not None:
            return {"lat": me["lat"], "lon": me["lon"], "source": "node"}
        n = self.cfg.node
        if n.home_lat is not None and n.home_lon is not None:
            return {"lat": n.home_lat, "lon": n.home_lon, "source": "config"}
        return None

    def nodes_changed(self) -> None:
        """Avisa a las webs abiertas de que la lista de nodos ha cambiado fuera de la radio (p. ej. una limpieza)."""
        self._emit("nodes", None)
        self._emit("status", self.status())

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners.discard(q)

    def _emit(self, kind: str, data: Any) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait((kind, data))
            except asyncio.QueueFull:
                pass   # cliente lento: se le pierde algún evento; al reconectar recarga todo
