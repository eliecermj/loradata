import base64
import asyncio
import time
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from loradata.config import AppConfig
from loradata.radio import Radio, SendError
from loradata.store import BROADCAST, Store
from loradata.web import create_app

ME = 0xA35C50E8
PEER = 0x9EA1B070


class FakeIface:
    def __init__(self):
        self.myInfo = NS(my_node_num=ME)
        self.metadata = NS(firmware_version="2.7.26")
        ch = lambda i, role, name: NS(index=i, role=role, settings=NS(name=name))
        self.localNode = NS(
            channels=[ch(0, 1, ""), ch(1, 2, "Iberia"), ch(2, 0, "")],
            localConfig=NS(lora=NS(use_preset=True, modem_preset=0)))
        self.nodes = {
            "!a35c50e8": {"num": ME, "user": {"id": "!a35c50e8", "longName": "Casa", "shortName": "CASA",
                                               "hwModel": "HELTEC_V4", "publicKey": "x"}},
            "!9ea1b070": {"num": PEER, "user": {"id": "!9ea1b070", "longName": "San Juan", "shortName": "b070",
                                                 "hwModel": "HELTEC_V3"}, "snr": -7.0, "hopsAway": 2,
                          "lastHeard": 1795898000, "deviceMetrics": {"batteryLevel": 80}},
        }
        self.sent = []
        self.closed = False

    def sendText(self, text, **kw):
        self.sent.append((text, kw))
        return NS(id=1000 + len(self.sent))

    def close(self):
        self.closed = True


def make(tmp_path=None):
    cfg = AppConfig()
    store = Store(":memory:")
    fake = FakeIface()
    radio = Radio(cfg, store, factory=lambda: fake)
    radio.iface = fake
    radio._on_connected(fake)
    return radio, store, fake


def text_pkt(frm, to, text, pid, channel=0, **kw):
    p = {"from": frm, "to": to, "id": pid, "rxTime": int(time.time()), "rxSnr": -3.5, "rxRssi": -110,
         "hopStart": 3, "hopLimit": 1, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": text, **kw}}
    if channel:
        p["channel"] = channel
    return p


def routing_pkt(frm, request_id, reason=None):
    r = {} if reason is None else {"errorReason": reason}
    return {"from": frm, "to": ME, "id": 9, "decoded": {"portnum": "ROUTING_APP", "requestId": request_id, "routing": r}}


def test_connect_loads_channels_and_nodes():
    radio, store, _ = make()
    assert radio.channels == [{"index": 0, "name": "LongFast", "role": "primary"},
                              {"index": 1, "name": "Iberia", "role": "secondary"}]
    st = radio.status()
    assert st["connected"] and st["me"]["long_name"] == "Casa" and st["me"]["id"] == "!a35c50e8"
    peer = store.node(PEER)
    assert peer["long_name"] == "San Juan" and peer["hops"] == 2 and peer["battery"] == 80
    assert store.node(ME)["has_key"] == 1


def test_incoming_channel_and_dm_messages():
    radio, store, _ = make()
    radio.handle_packet(text_pkt(PEER, BROADCAST, "hola Iberia", 1, channel=1))
    radio.handle_packet(text_pkt(PEER, BROADCAST, "hola Iberia", 1, channel=1))   # repetido: se ignora
    radio.handle_packet(text_pkt(PEER, ME, "solo para ti", 2))
    ch = store.messages("ch:1")
    assert [m["text"] for m in ch] == ["hola Iberia"]
    assert ch[0]["hops"] == 2 and ch[0]["direction"] == "in"
    dm = store.messages(f"dm:{PEER}")
    assert [m["text"] for m in dm] == ["solo para ti"]
    convs = {c["conv"]: c for c in store.conversations()}
    assert convs["ch:1"]["unread"] == 1 and convs[f"dm:{PEER}"]["unread"] == 1
    store.mark_read("ch:1", ch[0]["id"])
    assert {c["conv"]: c for c in store.conversations()}["ch:1"]["unread"] == 0


def test_packets_update_nodes():
    radio, store, _ = make()
    new = 0x064916C9
    radio.handle_packet({"from": new, "to": BROADCAST, "id": 5, "rxSnr": -3.75, "hopStart": 3, "hopLimit": 3,
                         "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {"deviceMetrics": {
                             "batteryLevel": 100, "voltage": 4.19, "channelUtilization": 27.0}}}})
    radio.handle_packet({"from": new, "to": BROADCAST, "id": 6, "decoded": {"portnum": "NODEINFO_APP", "user": {
        "id": "!064916c9", "longName": "Nuevo", "shortName": "NUEV", "hwModel": "RAK4631"}}})
    radio.handle_packet({"from": new, "to": BROADCAST, "id": 7, "decoded": {"portnum": "POSITION_APP", "position": {
        "latitude": 39.03, "longitude": -1.86, "altitude": 681}}})
    n = store.node(new)
    assert (n["long_name"], n["hw_model"], n["battery"], n["hops"], n["lat"]) == ("Nuevo", "RAK4631", 100, 0, 39.03)
    assert n["snr"] == -3.75   # el paquete sin rxSnr no borra el valor anterior


async def test_send_channel_and_ack_states():
    radio, store, fake = make()
    row = await radio.send_text("ch:1", "  hola a todos ")
    assert fake.sent[0][0] == "hola a todos"
    assert fake.sent[0][1]["destinationId"] == BROADCAST and fake.sent[0][1]["channelIndex"] == 1
    assert fake.sent[0][1]["wantAck"] is True
    assert row["status"] == "pending" and row["conv"] == "ch:1" and row["direction"] == "out"
    radio.handle_packet(routing_pkt(ME, row["packet_id"]))            # confirmación implícita
    assert store.messages("ch:1")[-1]["status"] == "relayed"


async def test_send_dm_delivered_and_failed():
    radio, store, fake = make()
    a = await radio.send_text(f"dm:{PEER}", "¿me oyes?")
    assert fake.sent[0][1]["destinationId"] == PEER
    radio.handle_packet(routing_pkt(ME, a["packet_id"]))               # un vecino lo repite
    assert store.outgoing(a["packet_id"], ME)["status"] == "relayed"
    radio.handle_packet(routing_pkt(PEER, a["packet_id"]))             # el destinatario confirma
    assert store.outgoing(a["packet_id"], ME)["status"] == "delivered"
    radio.handle_packet(routing_pkt(ME, a["packet_id"], "MAX_RETRANSMIT"))  # ya entregado: no cambia
    assert store.outgoing(a["packet_id"], ME)["status"] == "delivered"
    b = await radio.send_text(f"dm:{PEER}", "otro")
    radio.handle_packet(routing_pkt(ME, b["packet_id"], "MAX_RETRANSMIT"))
    m = store.outgoing(b["packet_id"], ME)
    assert (m["status"], m["error"]) == ("failed", "MAX_RETRANSMIT")
    assert [x["text"] for x in store.messages(f"dm:{PEER}")] == ["¿me oyes?", "otro"]


async def test_ack_arriving_before_message_is_saved():
    radio, store, fake = make()
    radio.handle_packet(routing_pkt(PEER, 1001))   # el próximo envío tendrá id 1001
    row = await radio.send_text(f"dm:{PEER}", "rápido")
    assert row["packet_id"] == 1001 and row["status"] == "delivered"


async def test_send_validation():
    radio, store, fake = make()
    with pytest.raises(SendError, match="vacío"):
        await radio.send_text("ch:0", "   ")
    with pytest.raises(SendError, match="bytes"):
        await radio.send_text("ch:0", "ñ" * 101)        # 202 bytes
    with pytest.raises(SendError, match="no existe"):
        await radio.send_text("ch:2", "hola")           # canal desactivado
    with pytest.raises(SendError, match="no válido"):
        await radio.send_text(f"dm:{ME}", "a mí mismo")
    radio.state = "waiting"
    with pytest.raises(SendError, match="conexión"):
        await radio.send_text("ch:0", "hola")
    assert fake.sent == []


async def test_supervisor_reconnects_after_lost(monkeypatch):
    cfg = AppConfig()
    cfg.node.retry_min_s = 0.01   # sin validar al asignar: reintentos casi inmediatos para el test
    store = Store(":memory:")
    made = []

    def factory():
        if len(made) == 1:
            made.append(None)
            raise ConnectionRefusedError("rechazada")
        f = FakeIface()
        made.append(f)
        return f

    radio = Radio(cfg, store, factory=factory)
    await radio.start()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if radio.state == "connected":
            break
    assert radio.state == "connected" and radio.iface is made[0]
    radio._on_lost(made[0])
    for _ in range(300):
        await asyncio.sleep(0.01)
        if len(made) >= 3 and radio.state == "connected":
            break
    assert made[0].closed and radio.iface is made[2] and radio.state == "connected"
    await radio.stop()


def test_web_api():
    radio, store, fake = make()
    radio.handle_packet(text_pkt(PEER, BROADCAST, "hola", 1))
    app = create_app(radio.cfg, store, radio, background=False)
    with TestClient(app) as c:
        st = c.get("/api/status").json()
        assert st["connected"] and st["messages"] == 1 and st["nodes"] == 2
        assert {n["num"] for n in c.get("/api/nodes").json()} == {ME, PEER}
        assert c.get("/api/messages", params={"conv": "ch:0"}).json()[0]["text"] == "hola"
        assert c.get("/api/messages", params={"conv": "x"}).status_code == 400
        r = c.post("/api/send", json={"conv": "ch:0", "text": "respuesta", "reply_id": 1})
        assert r.status_code == 200 and r.json()["reply_id"] == 1
        assert fake.sent[0][1]["replyId"] == 1
        assert c.post("/api/send", json={"conv": "ch:7", "text": "x"}).status_code == 409
        last = c.get("/api/conversations").json()[0]
        assert last["unread"] == 1
        c.post("/api/conversations/ch:0/read", json={"last_id": last["last_id"]})
        assert c.get("/api/conversations").json()[0]["unread"] == 0
        assert c.get("/").status_code == 200


def test_positions_precision_and_home():
    radio, store, _ = make()
    assert radio.status()["home"] is None                       # el nodo local aún no tiene posición
    radio.cfg.node.home_lat, radio.cfg.node.home_lon = 40.0, -3.0
    assert radio.status()["home"] == {"lat": 40.0, "lon": -3.0, "source": "config"}
    radio.handle_packet({"from": ME, "to": BROADCAST, "id": 1, "decoded": {"portnum": "POSITION_APP", "position": {
        "latitude": 40.3184, "longitude": -3.7893, "altitude": 684}}})
    assert radio.status()["home"] == {"lat": 40.3184, "lon": -3.7893, "source": "node"}
    radio.handle_packet({"from": PEER, "to": BROADCAST, "id": 2, "decoded": {"portnum": "POSITION_APP", "position": {
        "latitude": 39.03, "longitude": -1.86, "precisionBits": 13}}})
    radio.handle_packet({"from": PEER, "to": BROADCAST, "id": 3, "decoded": {"portnum": "POSITION_APP", "position": {}}})
    n = store.node(PEER)
    assert (n["lat"], n["lon"], n["pos_precision"]) == (39.03, -1.86, 13)   # la posición vacía no la borra


def test_old_database_gets_new_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE nodes (num INTEGER PRIMARY KEY, id TEXT, lat REAL, lon REAL)")
    con.commit()
    con.close()
    Store(db).close()
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(nodes)")}
    assert "pos_precision" in cols


async def test_settings_change_node_and_reconnect(monkeypatch):
    cfg = AppConfig()
    store = Store(":memory:")
    hosts = []

    def factory():
        hosts.append(cfg.node.host)
        if cfg.node.host == "192.168.0.146":
            raise ConnectionRefusedError("nodo antiguo")
        return FakeIface()

    radio = Radio(cfg, store, factory=factory)
    await radio.start()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if radio.state == "waiting":
            break
    assert radio.state == "waiting"                      # el nodo antiguo no responde (espera 5 s)
    await radio.apply_settings({"host": "192.168.0.200", "port": 4403, "home_lat": 40.3185, "home_lon": -3.7895})
    for _ in range(100):
        await asyncio.sleep(0.01)
        if radio.state == "connected":
            break
    assert radio.state == "connected" and hosts[-1] == "192.168.0.200"   # sin esperar al reintento
    await radio.stop()
    # los ajustes se guardan y se recuperan al arrancar de nuevo
    cfg2 = AppConfig()
    radio2 = Radio(cfg2, store, factory=factory)
    assert radio2.settings() == {"host": "192.168.0.200", "port": 4403, "home_lat": 40.3185, "home_lon": -3.7895}
    assert radio2.home() == {"lat": 40.3185, "lon": -3.7895, "source": "config"}


def test_settings_api_validation():
    radio, store, fake = make()
    app = create_app(radio.cfg, store, radio, background=False)
    with TestClient(app) as c:
        assert c.get("/api/settings").json()["host"] == "192.168.0.146"
        assert c.put("/api/settings", json={"host": "mal host", "port": 4403}).status_code == 422
        assert c.put("/api/settings", json={"host": "10.0.0.5", "port": 70000}).status_code == 422
        assert c.put("/api/settings", json={"host": "10.0.0.5", "port": 4403, "home_lat": 40}).status_code == 422
        r = c.put("/api/settings", json={"host": "meshtastic.local", "port": 4403, "home_lat": None, "home_lon": None})
        assert r.status_code == 200 and r.json()["host"] == "meshtastic.local"
        assert radio._lost.is_set()                       # estaba conectado: se fuerza la reconexión


async def test_local_telemetry_and_reboot():
    radio, store, fake = make()
    rebooted = []
    fake.localNode.reboot = lambda secs=10: rebooted.append(secs)
    radio.handle_packet({"from": ME, "to": BROADCAST, "id": 50, "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {
        "localStats": {"uptimeSeconds": 900, "channelUtilization": 21.5, "airUtilTx": 0.5, "numPacketsTx": 12,
                       "numPacketsRx": 340, "numOnlineNodes": 60, "numTotalNodes": 130, "noiseFloor": -110}}}})
    radio.handle_packet({"from": ME, "to": BROADCAST, "id": 51, "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {
        "deviceMetrics": {"batteryLevel": 101, "voltage": 4.3, "channelUtilization": 22.0}}}})
    radio.handle_packet({"from": PEER, "to": BROADCAST, "id": 52, "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {
        "deviceMetrics": {"batteryLevel": 50}}}})              # de otro nodo: no es telemetría local
    info = radio.local_info()
    assert info["telemetry"]["localStats"]["numOnlineNodes"] == 60
    assert info["telemetry"]["deviceMetrics"]["batteryLevel"] == 101
    assert store.node(ME)["battery"] == 101 and store.node(PEER)["battery"] == 50
    # se conserva tras reiniciar LoraData
    radio2 = Radio(radio.cfg, store, factory=lambda: fake)
    assert radio2.telemetry["localStats"]["noiseFloor"] == -110
    app = create_app(radio.cfg, store, radio, background=False)
    with TestClient(app) as c:
        assert c.get("/api/local").json()["telemetry"]["localStats"]["numPacketsRx"] == 340
        assert c.post("/api/node/reboot").json() == {"ok": True}
        assert rebooted == [5]
        radio.state = "waiting"
        assert c.post("/api/node/reboot").status_code == 409


async def test_screen_off_and_restore():
    radio, store, fake = make()
    written = []
    fake.localNode.localConfig.display = NS(screen_on_secs=30)
    fake.localNode.writeConfig = lambda name: written.append((name, fake.localNode.localConfig.display.screen_on_secs))
    app = create_app(radio.cfg, store, radio, background=False)
    with TestClient(app) as c:
        r = c.post("/api/node/screen", json={"off": True}).json()
        assert r["radio"]["screen_on_secs"] == 1 and written == [("display", 1)]
        c.post("/api/node/screen", json={"off": True})              # repetir no pierde el valor anterior
        r = c.post("/api/node/screen", json={"off": False}).json()
        assert r["radio"]["screen_on_secs"] == 30 and written[-1] == ("display", 30)
        radio.state = "waiting"
        assert c.post("/api/node/screen", json={"off": True}).status_code == 409


def test_battery_estimate():
    from loradata.radio import battery_estimate
    t0 = 1_800_000_000
    row = lambda m, pct, ext=False: {"ts": t0 + m * 60, "pct": pct, "mv": None, "ext": int(ext)}
    # con USB antes; después descarga del 100 al 90 % en 2 h → 5 %/h → quedan 18 h
    rows = [row(0, 100, True), row(10, 100, True)] + [row(20 + i * 30, 100 - i * 2.5) for i in range(5)]
    e = battery_estimate(rows, t0)
    assert e["state"] == "discharging" and e["rate"] == 5.0 and e["hours"] == 18.0
    assert e["since"] == t0 + 20 * 60                     # el tramo empieza al quitar el USB
    # poco tiempo de datos: aún no hay estimación
    e = battery_estimate([row(0, 80), row(10, 79)], t0)
    assert e["state"] == "discharging" and e["hours"] is None
    # cargando del 60 al 70 % en 1 h → llena en 3 h
    e = battery_estimate([row(0, 60, True), row(60, 70, True)], t0)
    assert e["state"] == "charging" and e["hours"] == 3.0
    # con USB y llena (o el nodo solo dice «alimentado»)
    assert battery_estimate([row(0, None, True)], t0)["state"] == "full"
    assert battery_estimate([], t0) is None


async def test_battery_samples_from_telemetry():
    radio, store, fake = make()
    t = 1_800_000_000
    for i in range(4):                                  # cada 40 min baja un 4 %
        radio.handle_packet({"from": ME, "to": BROADCAST, "id": 60 + i, "rxTime": t + i * 2400, "decoded": {
            "portnum": "TELEMETRY_APP", "telemetry": {"deviceMetrics": {"batteryLevel": 90 - 4 * i, "voltage": 4.0}}}})
    rows = store.battery_since(t)
    assert [r["pct"] for r in rows] == [90, 86, 82, 78] and rows[0]["mv"] == 4000


async def test_reconnects_before_writing_on_stale_connection():
    cfg = AppConfig()
    store = Store(":memory:")
    made = []

    def factory():
        f = FakeIface()
        made.append(f)
        return f

    radio = Radio(cfg, store, factory=factory)
    await radio.start()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if radio.state == "connected":
            break
    radio.last_rx = time.time() - 600                    # conexión callada: probablemente muerta
    t = time.time()
    row = await radio.send_text("ch:0", "hola")
    assert time.time() - t < 2                            # sin la espera normal entre reintentos (5 s)
    assert len(made) == 2 and made[0].closed              # se rehízo la conexión antes de enviar
    assert made[0].sent == [] and made[1].sent[0][0] == "hola" and row["status"] == "pending"
    await radio.stop()


def test_switching_node_clears_previous_telemetry():
    radio, store, fake = make()
    radio.handle_packet({"from": ME, "to": BROADCAST, "id": 70, "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {
        "deviceMetrics": {"batteryLevel": 80, "voltage": 4.0}}}})
    assert radio.telemetry and store.battery_since(0)
    other = FakeIface()
    other.myInfo = NS(my_node_num=0xF6FAB738)
    radio._on_connected(other)
    assert radio.telemetry == {} and store.battery_since(0) == [] and store.kv_get("telemetry") == "{}"
    radio._on_connected(other)                            # reconectar al mismo nodo no borra nada nuevo
    assert radio.my_num == 0xF6FAB738


async def test_scan_identifies_meshtastic_nodes():
    """Un servidor falso que habla la API TCP se identifica; uno que no, sale como equipo desconocido."""
    import ipaddress
    import struct

    from meshtastic.protobuf import mesh_pb2

    from loradata import scan as netscan

    def frame(m):
        b = m.SerializeToString()
        return b"\x94\xc3" + struct.pack(">H", len(b)) + b

    async def fake_node(r, w):
        await r.readexactly(4)
        w.write(b"debug log\r\n" + frame(mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x92542C70))))
        w.write(frame(mesh_pb2.FromRadio(metadata=mesh_pb2.DeviceMetadata(firmware_version="2.7.26"))))
        user = mesh_pb2.User(long_name="Beiel 2c70", short_name="2c70", hw_model=mesh_pb2.HardwareModel.HELTEC_V4)
        w.write(frame(mesh_pb2.FromRadio(node_info=mesh_pb2.NodeInfo(num=0x92542C70, user=user))))
        await w.drain()
        await r.read()
        w.close()

    async def silent(r, w):
        await r.read()
        w.close()

    node = await asyncio.start_server(fake_node, "127.0.0.1", 0)
    other = await asyncio.start_server(silent, "127.0.0.1", 0)
    port, other_port = node.sockets[0].getsockname()[1], other.sockets[0].getsockname()[1]
    async with node, other:
        info = await netscan.identify("127.0.0.1", port, timeout=3)
        assert info == {"num": 0x92542C70, "id": "!92542c70", "firmware": "2.7.26", "long_name": "Beiel 2c70",
                        "short_name": "2c70", "hw_model": "HELTEC_V4"}
        assert await netscan.identify("127.0.0.1", other_port, timeout=0.5) is None
        net = [ipaddress.IPv4Network("127.0.0.0/30")]
        found = await netscan.scan(net, port)
        assert [(n["host"], n["meshtastic"], n["current"]) for n in found] == [("127.0.0.1", True, False)]
        found = await netscan.scan(net, port, skip={"127.0.0.1": {"num": 1, "long_name": "Yo"}})
        assert found[0]["current"] and found[0]["long_name"] == "Yo"


def test_scan_api_rejects_bad_port():
    radio, store, _ = make()
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        assert c.post("/api/scan", json={"port": 0}).status_code == 422


def test_prune_old_nodes_keeps_me_favorites_and_message_authors():
    radio, store, _ = make()
    now = int(time.time())
    store.upsert_node(1001, long_name="viejo", last_heard=now - 3 * 86400)
    store.upsert_node(1002, long_name="sin oír nunca")
    store.upsert_node(1003, long_name="favorito", last_heard=now - 3 * 86400, favorite=1)
    store.upsert_node(1004, long_name="escribió", last_heard=now - 3 * 86400)
    store.upsert_node(1005, long_name="reciente", last_heard=now - 3600)
    store.upsert_node(ME, last_heard=now - 3 * 86400)
    radio.handle_packet(text_pkt(1004, BROADCAST, "hola", 77))
    store.upsert_node(1004, last_heard=now - 3 * 86400)
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        assert c.post("/api/nodes/prune", json={"max_age_s": 60}).status_code == 422
        r = c.post("/api/nodes/prune", json={"max_age_s": 86400}).json()
    left = {n["num"] for n in store.nodes()}
    assert {1001, 1002}.isdisjoint(left) and {1003, 1004, 1005, ME} <= left
    assert r["deleted"] >= 2 and r["nodes"] == len(left)
    store.upsert_node(1006, last_heard=now - 3 * 86400)
    assert store.prune_nodes(now - 86400) == 2          # sin lista de excepciones: el 1006 y este nodo


class FakeNode:
    """localNode con canales protobuf reales, que guarda lo que se escribe."""
    def __init__(self, fail=False):
        from meshtastic.protobuf import channel_pb2
        self.channels = [channel_pb2.Channel(index=i) for i in range(8)]
        self.channels[0].role = channel_pb2.Channel.Role.PRIMARY
        self.channels[0].settings.psk = b"\x01"
        self.channels[1].role = channel_pb2.Channel.Role.SECONDARY
        self.channels[1].settings.name = "Iberia"
        self.channels[1].settings.psk = bytes(range(32))
        self.localConfig = NS(lora=NS(use_preset=True, modem_preset=0))
        self.written, self.fail = [], fail

    def getChannelByChannelIndex(self, i):
        return self.channels[i] if 0 <= i < len(self.channels) else None

    def _getAdminChannelIndex(self):
        return 0

    def writeChannel(self, i, adminIndex=0):
        if self.fail:
            raise RuntimeError("sin respuesta")
        self.written.append((i, self.channels[i].SerializeToString()))


def test_channels_add_and_remove_keep_indexes():
    radio, store, fake = make()
    fake.localNode = node = FakeNode()
    radio.last_rx = time.time()
    radio.handle_packet(text_pkt(PEER, BROADCAST, "en el canal 2 antiguo", 5, channel=2))   # historial en el hueco 2
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        slots = c.get("/api/channels").json()
        assert [s["crypto"] for s in slots[:2]] == ["default", "aes256"] and slots[2]["role"] == "disabled"
        r = c.post("/api/channels", json={"name": "Familia", "key": "random"}).json()
        assert r["index"] == 3                                  # el 2 tiene mensajes guardados: se salta
        assert len(node.channels[3].settings.psk) == 32 and node.written[-1][0] == 3
        assert {"index": 3, "name": "Familia", "role": "secondary"} in radio.channels
        assert c.post("/api/channels", json={"name": "familia"}).status_code == 409        # repetido
        assert c.post("/api/channels", json={"name": "Club", "key": "custom", "psk": "no-base64"}).status_code == 422
        assert c.post("/api/channels", json={"name": "Demasiado largo"}).status_code == 422
        key = base64.b64encode(bytes(16)).decode()
        assert c.post("/api/channels", json={"name": "Club", "key": "custom", "psk": key}).json()["index"] == 4
        assert c.delete("/api/channels/0").status_code == 422
        r = c.delete("/api/channels/1").json()
        assert node.channels[1].role == 0 and node.channels[3].settings.name == "Familia"    # no se mueve nada
        assert [s["index"] for s in r["channels"] if s["role"] != "disabled"] == [0, 3, 4]
        assert c.delete("/api/channels/1").status_code == 409


async def test_channel_write_failure_restores_channel():
    radio, store, fake = make()
    fake.localNode = node = FakeNode(fail=True)
    radio.last_rx = time.time()
    with pytest.raises(SendError):
        await radio.remove_channel(1)
    assert node.channels[1].role == 2 and node.channels[1].settings.name == "Iberia"


def test_favorites_set_on_node_and_synced_on_connect():
    radio, store, fake = make()
    fake.localNode = node = FakeNode()
    calls = []
    node.setFavorite = lambda n: calls.append(("set", n))
    node.removeFavorite = lambda n: calls.append(("remove", n))
    fake.nodesByNum = {PEER: {"num": PEER}}
    radio.last_rx = time.time()
    store.upsert_node(1234, long_name="olvidado por el nodo")
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        r = c.put(f"/api/nodes/{PEER}/favorite", json={"favorite": True})
        assert r.status_code == 200 and r.json()["favorite"] == 1 and calls == [("set", PEER)]
        assert fake.nodesByNum[PEER]["isFavorite"] is True
        assert c.put(f"/api/nodes/{PEER}/favorite", json={"favorite": False}).json()["favorite"] == 0
        assert calls[-1] == ("remove", PEER)
        assert c.put("/api/nodes/1234/favorite", json={"favorite": True}).status_code == 409   # no está en el nodo
        assert c.put(f"/api/nodes/{ME}/favorite", json={"favorite": True}).status_code == 409
        assert c.put("/api/nodes/999/favorite", json={"favorite": True}).status_code == 404
    # al conectar, los favoritos son exactamente los que dice el nodo
    store.upsert_node(1234, favorite=1)
    fake.nodes["!9ea1b070"]["isFavorite"] = True
    radio._on_connected(fake)
    assert store.node(PEER)["favorite"] == 1 and store.node(1234)["favorite"] == 0


async def test_set_role_writes_device_config():
    from meshtastic.protobuf import config_pb2
    radio, store, fake = make()
    fake.localNode = node = FakeNode()
    from meshtastic.protobuf import localonly_pb2
    node.localConfig = localonly_pb2.LocalConfig()
    written = []
    node.writeConfig = lambda seg: written.append((seg, node.localConfig.device.role))
    radio.last_rx = time.time()
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        assert c.put("/api/node/role", json={"role": "REPEATER"}).status_code == 422
        r = c.put("/api/node/role", json={"role": "CLIENT_BASE"})
        assert r.status_code == 200 and r.json()["radio"]["role"] == "CLIENT_BASE"
        assert written == [("device", config_pb2.Config.DeviceConfig.Role.CLIENT_BASE)]
        assert c.get("/api/status").json()["role"] == "CLIENT_BASE"
    def fail(seg):
        raise RuntimeError("sin respuesta")
    node.writeConfig = fail
    with pytest.raises(SendError):
        await radio.set_role("ROUTER_LATE")
    assert node.localConfig.device.role == config_pb2.Config.DeviceConfig.Role.CLIENT_BASE


def test_tune_socket_activa_keepalive():
    import socket
    from loradata.radio import tune_socket
    srv = socket.create_server(("127.0.0.1", 0))
    try:
        c = socket.create_connection(srv.getsockname())
        tune_socket(c)
        assert c.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        c.close()
    finally:
        srv.close()



def test_parse_psk_admite_formatos_de_las_apps():
    import base64
    from loradata.web import parse_psk
    key = bytes(range(32))
    std = base64.b64encode(key).decode()
    assert parse_psk(std) == key
    assert parse_psk(" " + std[:20] + "\n" + std[20:] + " ") == key          # con espacios y saltos
    assert parse_psk(base64.urlsafe_b64encode(key).decode().rstrip("=")) == key   # variante URL sin relleno
    assert parse_psk("AQ==") == b"\x01" and parse_psk("AQ") == b"\x01"
    assert parse_psk("no es base64!") is None
    assert parse_psk(base64.b64encode(b"x" * 20).decode()) is None            # 20 bytes: longitud no válida
    assert parse_psk("") is None


def test_change_channel_key_keeps_name_and_slot():
    radio, store, fake = make()
    fake.localNode = node = FakeNode()
    radio.last_rx = time.time()
    new = bytes(range(100, 132))
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        url_key = base64.urlsafe_b64encode(new).decode().rstrip("=")      # como la dan algunas apps
        r = c.put("/api/channels/1/key", json={"psk": url_key})
        assert r.status_code == 200
        assert bytes(node.channels[1].settings.psk) == new and node.channels[1].settings.name == "Iberia"
        assert node.written[-1][0] == 1
        assert next(s for s in r.json()["channels"] if s["index"] == 1)["psk"] == base64.b64encode(new).decode()
        assert c.put("/api/channels/1/key", json={"psk": "mal"}).status_code == 422
        assert c.put("/api/channels/0/key", json={"psk": url_key}).status_code == 422     # principal
        assert c.put("/api/channels/2/key", json={"psk": url_key}).status_code == 409     # hueco vacío
        assert "Cambiar clave" in c.post("/api/channels", json={"name": "Iberia"}).json()["detail"]


def test_change_owner_name():
    radio, store, fake = make()
    fake.localNode = node = FakeNode()
    calls = []
    node.setOwner = lambda long_name, short_name: calls.append((long_name, short_name))
    radio.last_rx = time.time()
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        r = c.put("/api/node/owner", json={"long_name": " Zetra Base ", "short_name": "ZTRB"})
        assert r.status_code == 200 and r.json()["long_name"] == "Zetra Base" and r.json()["short_name"] == "ZTRB"
        assert calls == [("Zetra Base", "ZTRB")]
        assert store.node(ME)["long_name"] == "Zetra Base"
        assert fake.nodes["!a35c50e8"]["user"]["shortName"] == "ZTRB"
        assert c.put("/api/node/owner", json={"long_name": "X", "short_name": "ZTRBX"}).status_code == 422
        assert c.put("/api/node/owner", json={"long_name": " ", "short_name": "Z"}).status_code == 422
        assert c.put("/api/node/owner", json={"long_name": "X", "short_name": "ññð"}).status_code == 422  # 6 bytes


def test_traceroute_request_and_response():
    radio, store, fake = make()
    sent = []
    fake.sendData = lambda data, **kw: sent.append(kw) or NS(id=777)
    radio.last_rx = time.time()
    events = radio.subscribe()
    RELAY = 0x11112222
    store.upsert_node(RELAY, long_name="Repetidor")
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        r = c.post(f"/api/nodes/{PEER}/traceroute").json()
        assert r["status"] == "pending" and r["id"] == 777 and sent[0]["destinationId"] == PEER
        assert sent[0]["wantResponse"] is True
        assert c.post(f"/api/nodes/{PEER}/traceroute").status_code == 409        # límite de 30 s
        assert c.post(f"/api/nodes/{ME}/traceroute").status_code == 409
        assert c.post("/api/nodes/42/traceroute").status_code == 404
        radio.handle_packet({"from": PEER, "to": ME, "id": 9, "hopStart": 3, "hopLimit": 2, "rxSnr": 5.5,
                             "decoded": {"portnum": "TRACEROUTE_APP", "requestId": 777, "traceroute": {
                                 "route": [RELAY], "snrTowards": [24, -40],
                                 "routeBack": [RELAY], "snrBack": [-128, 12]}}})
        t = c.get(f"/api/nodes/{PEER}/traceroute").json()
    assert t["status"] == "done"
    assert [h["num"] for h in t["towards"]] == [ME, RELAY, PEER]
    assert [h["snr"] for h in t["towards"]] == [None, 6.0, -10.0]
    assert t["towards"][1]["name"] == "Repetidor"
    assert [h["num"] for h in t["back"]] == [PEER, RELAY, ME] and t["back"][1]["snr"] is None
    kinds = []
    while not events.empty():
        kinds.append(events.get_nowait()[0])
    assert kinds.count("trace") >= 2


def test_traceroute_failure_from_routing():
    radio, store, fake = make()
    fake.sendData = lambda data, **kw: NS(id=888)
    radio.last_rx = time.time()
    asyncio.run(radio.traceroute(PEER))
    radio.handle_packet({"from": ME, "to": ME, "decoded": {"portnum": "ROUTING_APP", "requestId": 888,
                                                          "routing": {"errorReason": "NO_RESPONSE"}}})
    t = radio.last_trace(PEER)
    assert t["status"] == "failed" and t["error"] == "NO_RESPONSE"

ME_USER = {"id": "!a35c50e8", "longName": "Casa", "shortName": "CASA", "hwModel": "HELTEC_V4",
           "publicKey": base64.b64encode(bytes(range(32))).decode(), "macaddr": "o1xQ6A=="}


async def test_missing_public_key_requests_user_info_once():
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    radio, store, fake = make()
    fake.nodesByNum = {ME: {"num": ME, "user": ME_USER}}
    sent = []
    fake.sendData = lambda data, **kw: sent.append((data, kw)) or NS(id=555)
    radio.last_rx = time.time()
    store.upsert_node(PEER, has_key=1)
    a = await radio.send_text(f"dm:{PEER}", "Hola")
    radio.handle_packet(routing_pkt(ME, a["packet_id"], "PKI_SEND_FAIL_PUBLIC_KEY"))
    await asyncio.sleep(0.05)
    m = store.outgoing(a["packet_id"], ME)
    assert (m["status"], m["error"]) == ("failed", "PKI_SEND_FAIL_PUBLIC_KEY")
    assert store.node(PEER)["has_key"] == 0                      # ya no dice que tiene su clave
    assert len(sent) == 1
    data, kw = sent[0]
    assert kw["destinationId"] == PEER and kw["wantResponse"] is True and kw["channelIndex"] == 0
    assert kw["portNum"] == portnums_pb2.PortNum.NODEINFO_APP
    u = mesh_pb2.User.FromString(data)
    assert (u.id, u.long_name, u.public_key) == ("!a35c50e8", "Casa", bytes(range(32)))
    b = await radio.send_text(f"dm:{PEER}", "Hola otra vez")      # otro fallo enseguida: no se repite la petición
    radio.handle_packet(routing_pkt(ME, b["packet_id"], "PKI_SEND_FAIL_PUBLIC_KEY"))
    await asyncio.sleep(0.05)
    assert len(sent) == 1
    radio.handle_packet({"from": PEER, "to": ME, "id": 77, "decoded": {"portnum": "NODEINFO_APP", "user": {
        "id": "!9ea1b070", "longName": "San Juan", "publicKey": "AAAA"}}})
    assert store.node(PEER)["has_key"] == 1                      # contesta con su clave


def test_user_info_api():
    radio, store, fake = make()
    fake.nodesByNum = {ME: {"num": ME, "user": ME_USER}}
    sent = []
    fake.sendData = lambda data, **kw: sent.append(kw) or NS(id=556)
    radio.last_rx = time.time()
    with TestClient(create_app(radio.cfg, store, radio, background=False)) as c:
        assert c.post(f"/api/nodes/{PEER}/userinfo").json() == {"requested": True, "num": PEER}
        assert sent[0]["destinationId"] == PEER and sent[0]["wantResponse"] is True
        assert c.post(f"/api/nodes/{ME}/userinfo").status_code == 409
        assert c.post("/api/nodes/42/userinfo").status_code == 404
