"""Carga y valida config.yaml."""

from __future__ import annotations

import ipaddress
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class NodeConfig(BaseModel):
    """Nodo Meshtastic conectado por WiFi (API TCP)."""

    host: str = "192.168.0.146"
    port: int = Field(4403, ge=1, le=65535)
    connect_timeout_s: float = Field(60, ge=5)      # espera a que el nodo envíe su configuración
    retry_min_s: float = Field(5, ge=1)             # reintento tras perder la conexión (crece hasta retry_max_s)
    retry_max_s: float = Field(120, ge=1)
    # Si no llega ningún paquete en este tiempo se da la conexión por muerta y se reconecta. Algunos nodos
    # (p. ej. Heltec V3 con WiFi, poca memoria) dejan de enviar al cliente TCP sin cerrar la conexión.
    idle_reconnect_s: float = Field(120, ge=60)
    # Antes de escribir al nodo (enviar, reiniciar…), si lleva este tiempo sin enviar nada se reconecta primero,
    # para no escribir en una conexión muerta y perder la orden.
    stale_before_write_s: float = Field(90, ge=20)
    # Posición para medir distancias y centrar el mapa si el nodo local no tiene GPS ni posición fija.
    home_lat: float | None = Field(None, ge=-90, le=90)
    home_lon: float | None = Field(None, ge=-180, le=180)


class MessagesConfig(BaseModel):
    max_bytes: int = Field(200, ge=10, le=228)      # límite de Meshtastic: 228 bytes de carga útil
    want_ack: bool = True                           # pedir confirmación (el nodo reintenta y avisa del resultado)
    hop_limit: int | None = Field(None, ge=1, le=7)  # None = el configurado en el nodo


class StorageConfig(BaseModel):
    db_path: Path = Path("data/loradata.db")
    log_path: Path | None = Path("data/loradata.log")


class WebConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8095
    allowed_networks: list[str] = [
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fe80::/10", "fc00::/7",
    ]

    @field_validator("allowed_networks")
    @classmethod
    def _nets(cls, v):
        for n in v:
            net = ipaddress.ip_network(n, strict=False)
            if not (net.is_private or net.is_loopback or net.is_link_local):
                raise ValueError(f"{n} no es una red local")
        return v


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = "Europe/Madrid"
    node: NodeConfig = NodeConfig()
    messages: MessagesConfig = MessagesConfig()
    storage: StorageConfig = StorageConfig()
    web: WebConfig = WebConfig()


def load_config(path: Path) -> AppConfig:
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = AppConfig.model_validate(data)
    # rutas relativas: respecto a la carpeta del config.yaml
    base = path.resolve().parent
    if not cfg.storage.db_path.is_absolute():
        cfg.storage.db_path = base / cfg.storage.db_path
    if cfg.storage.log_path and not cfg.storage.log_path.is_absolute():
        cfg.storage.log_path = base / cfg.storage.log_path
    return cfg
