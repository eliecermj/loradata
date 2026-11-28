# LoraData

Web local para **leer y enviar mensajes** de la malla Meshtastic a través de un nodo conectado por WiFi
(Heltec V4), sin depender de la app del móvil.

LoraData se conecta a la API TCP del nodo (puerto 4403) y:

- Guarda en SQLite todos los **mensajes** de los canales y los **directos** (DM), recibidos y enviados.
- Mantiene la **lista de nodos** de la malla: nombre, hardware, cuándo se oyó, SNR, saltos, batería y posición.
- Permite **escribir** en cualquier canal del nodo o a un nodo concreto, con respuesta a un mensaje y el estado
  del envío: *enviando*, *repetido por la malla*, *recibido* (confirmado por el destinatario en los DM) o *fallido*.
- Actualiza la web en vivo (Server-Sent Events) y se reconecta sola si el nodo se reinicia o pierde el WiFi.

> El nodo solo admite **un cliente por WiFi a la vez**. Mientras LoraData esté conectado, la app del móvil por
> WiFi o la web del propio nodo le quitarán la conexión (y LoraData la recuperará al poco). Por Bluetooth no
> hay conflicto.

La web solo responde a la red local (`web.allowed_networks`).

## Puesta en marcha en el PC

```powershell
cd C:\projects\loradata
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy config.example.yaml config.yaml
.venv\Scripts\python -m loradata          # http://localhost:8095
.venv\Scripts\python -m pytest            # tests
```

## Despliegue en la Synology

1. Desde el PC, con la carpeta compartida `docker` abierta en el Explorador:
   ```powershell
   .\deploy\publicar-nas.ps1 -Destino "\\192.168.0.10\docker\loradata"
   ```
   Copia el código a `src\`, crea `config\config.yaml` (solo la primera vez; `-ActualizarConfig` lo sobrescribe)
   y `.env` con PUID/PGID.
2. En la NAS, por SSH:
   ```sh
   cd /volume1/docker/loradata && sudo docker-compose up -d --build
   sudo docker logs -f loradata
   ```
3. Abre `http://192.168.0.10:8095`.

Si el log dice que no puede escribir en `/config/data`, corrige el propietario de la carpeta:
`sudo chown -R 1026:100 /volume1/docker/loradata/config`.

## API

| Ruta | Qué hace |
|---|---|
| `GET /api/status` | Estado de la conexión, este nodo, canales y totales |
| `GET /api/nodes` | Nodos conocidos |
| `GET /api/conversations` | Canales y DM con mensajes: último mensaje y no leídos |
| `GET /api/messages?conv=ch:0&before_id=&limit=100` | Mensajes de una conversación (`ch:N` canal, `dm:NUM` directo) |
| `POST /api/conversations/{conv}/read` | Marca como leído hasta `last_id` |
| `POST /api/send` | Envía `{"conv": "ch:0", "text": "…", "reply_id": null}` |
| `GET /api/events` | Eventos en vivo: `status`, `message`, `node`, `nodes` |
