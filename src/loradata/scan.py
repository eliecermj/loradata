"""Búsqueda de nodos Meshtastic en la red local: equipos con la API TCP (puerto 4403) abierta.

Se prueban las redes /24 de las interfaces del propio equipo (en la NAS el contenedor usa la red del host) y la
del nodo configurado. A cada equipo con el puerto abierto se le pide su identidad con el saludo de la API
(want_config): número, nombre, placa y firmware. El nodo solo admite un cliente TCP a la vez, así que ese saludo
le quita la conexión un momento a quien la tenga (la app del móvil); por eso al nodo al que LoraData está
conectado no se le saluda: sus datos se toman de la base de datos.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import random
import socket
import struct
from typing import Any

log = logging.getLogger("loradata.scan")

START1, START2 = 0x94, 0xC3
MAX_HOSTS = 1024           # como mucho cuatro redes /24


def local_networks(extra_hosts: list[str] = ()) -> list[ipaddress.IPv4Network]:
    """Redes /24 privadas en las que buscar: las de este equipo y las de las direcciones indicadas."""
    ips: set[str] = set()
    with contextlib.suppress(OSError):
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    for target in [*extra_hosts, "10.255.255.255"]:      # esta última: la interfaz de la ruta por defecto
        # Un socket UDP «conectado» no envía nada, pero dice por qué interfaz saldría el tráfico.
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 9))
            ips.add(s.getsockname()[0])
    for h in extra_hosts:
        with contextlib.suppress(ValueError):
            ips.add(str(ipaddress.IPv4Address(h)))
    nets: list[ipaddress.IPv4Network] = []
    for ip in sorted(ips):
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if not addr.is_private or addr.is_loopback or addr.is_link_local:
            continue
        net = ipaddress.IPv4Network(f"{ip}/24", strict=False)
        if net not in nets:
            nets.append(net)
    return nets


async def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    w.close()
    with contextlib.suppress(Exception):
        await w.wait_closed()
    return True


def _frame(msg) -> bytes:
    b = msg.SerializeToString()
    return bytes([START1, START2]) + struct.pack(">H", len(b)) + b


async def _read_frame(r: asyncio.StreamReader) -> bytes:
    while True:                                  # el nodo puede mezclar texto de depuración entre tramas
        if (await r.readexactly(1))[0] != START1:
            continue
        if (await r.readexactly(1))[0] != START2:
            continue
        (n,) = struct.unpack(">H", await r.readexactly(2))
        if n <= 512:
            return await r.readexactly(n)


async def identify(host: str, port: int, timeout: float = 6.0) -> dict[str, Any] | None:
    """Saluda al nodo por la API y devuelve su identidad, o None si no contesta como un nodo Meshtastic."""
    from meshtastic.protobuf import mesh_pb2

    info: dict[str, Any] = {}
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return None
    try:
        w.write(_frame(mesh_pb2.ToRadio(want_config_id=random.randint(1, 0x7FFFFFFF))))
        await w.drain()

        async def read():
            while True:
                fr = mesh_pb2.FromRadio()
                fr.ParseFromString(await _read_frame(r))
                kind = fr.WhichOneof("payload_variant")
                if kind == "my_info":
                    info["num"] = fr.my_info.my_node_num
                elif kind == "metadata":
                    info["firmware"] = fr.metadata.firmware_version or None
                elif kind == "node_info" and fr.node_info.num == info.get("num"):
                    u = fr.node_info.user
                    info.update(long_name=u.long_name or None, short_name=u.short_name or None,
                                hw_model=mesh_pb2.HardwareModel.Name(u.hw_model) if u.hw_model else None)
                elif kind == "config_complete_id":
                    return
                if "firmware" in info and "long_name" in info:    # lo demás (canales, nodos…) no hace falta
                    return

        with contextlib.suppress(Exception):         # sin respuesta válida a tiempo: no es un nodo
            await asyncio.wait_for(read(), timeout)
        with contextlib.suppress(Exception):
            w.write(_frame(mesh_pb2.ToRadio(disconnect=True)))
            await w.drain()
    finally:
        w.close()
        with contextlib.suppress(Exception):
            await w.wait_closed()
    if "num" not in info:
        return None
    info["id"] = f"!{info['num']:08x}"
    return info


async def scan(networks: list[ipaddress.IPv4Network], port: int = 4403, skip: dict[str, dict] | None = None,
               timeout: float = 1.5) -> list[dict[str, Any]]:
    """Busca equipos con el puerto abierto e identifica los nodos. `skip`: host → datos ya conocidos (no se saluda)."""
    skip = skip or {}
    hosts = [str(h) for net in networks for h in net.hosts()][:MAX_HOSTS]
    sem = asyncio.Semaphore(128)

    async def probe(h: str) -> str | None:
        async with sem:
            return h if await _port_open(h, port, timeout) else None

    open_hosts = [h for h in await asyncio.gather(*(probe(h) for h in hosts)) if h]
    log.info("Búsqueda de nodos en %s: puerto %s abierto en %s", ", ".join(map(str, networks)), port,
             ", ".join(open_hosts) or "ningún equipo")

    async def describe(h: str) -> dict[str, Any]:
        if h in skip:
            return {"host": h, "port": port, "current": True, "meshtastic": True, **skip[h]}
        info = await identify(h, port)
        return {"host": h, "port": port, "current": False, "meshtastic": info is not None, **(info or {})}

    found = await asyncio.gather(*(describe(h) for h in open_hosts))
    return sorted(found, key=lambda d: tuple(int(x) for x in d["host"].split(".")))
