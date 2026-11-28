"""Punto de entrada: python -m loradata [--config config.yaml]"""

from __future__ import annotations

import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .config import load_config
from .radio import Radio
from .store import Store
from .web import create_app

log = logging.getLogger("loradata")


def setup_logging(log_path: Path | None, level: str = "INFO") -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    if log_path:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        except OSError as e:
            log.error("No se puede escribir el log en %s (%s): solo se mostrará por consola. "
                      "Revisa los permisos de la carpeta (PUID/PGID).", log_path, e)
        else:
            fh.setFormatter(fmt)
            root.addHandler(fh)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    # la librería meshtastic es muy habladora y escribe errores de socket normales al reconectar
    logging.getLogger("meshtastic").setLevel(logging.CRITICAL)


def main() -> None:
    p = argparse.ArgumentParser(prog="loradata", description="Web local para una malla Meshtastic")
    p.add_argument("-c", "--config", default="config.yaml", type=Path)
    args = p.parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg.storage.log_path)
    if not args.config.exists():
        log.warning("No existe %s: se usan los valores por defecto", args.config)
    try:
        store = Store(cfg.storage.db_path)
    except Exception as e:
        sys.exit(f"No se puede abrir la base de datos {cfg.storage.db_path}: {e}. "
                 "En la NAS, revisa los permisos de la carpeta config (PUID/PGID en .env).")
    radio = Radio(cfg, store)
    app = create_app(cfg, store, radio)
    log.info("LoraData escuchando en %s:%s · nodo %s:%s · base de datos %s",
             cfg.web.host, cfg.web.port, cfg.node.host, cfg.node.port, cfg.storage.db_path)
    try:
        uvicorn.run(app, host=cfg.web.host, port=cfg.web.port, log_config=None, proxy_headers=False)
    finally:
        store.close()


if __name__ == "__main__":
    main()
