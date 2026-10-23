# ReClip — Contexto de dominio

Documento de referencia para el modelo de dominio y los flujos del sistema.
Las decisiones de arquitectura se registran en `docs/adr/`.

## Que es ReClip

Descargador self-hosted de media (video/audio/imagenes) con dos interfaces: web y bot de
Telegram. La implementacion actual vive en `app.py`; el objetivo operativo definido en ADR-0007 es
separar web y bot sin permitir varias instancias que compitan por el mismo estado o token.

## Motores de descarga

| Motor | Uso | Invocacion |
|-------|-----|------------|
| yt-dlp | Video MP4 / audio MP3 | `subprocess.run` en `download_sync()` |
| gallery-dl | Imagenes (posts de fotos, carruseles, enlaces directos) | `subprocess.run` en `gallery_dl_fetch()` (ADR-0001, ADR-0004) |

La eleccion del motor no es por sitio sino por **formato pedido** (`video`/`audio` -> yt-dlp,
`image` -> gallery-dl). La clasificacion del enlace se hace en `/api/info` (ADR-0003).

## Glosario

- **Job** (`jobs[job_id]`) — descarga web asincrona. Hoy usa `downloading` -> `done` | `error`;
  ADR-0006 lo amplia a `queued`, `downloading`, `done`, `error`, `expired` y `consumed`. Produce
  UN archivo (`file`, `filename`) o, para carruseles de 2-9 imagenes, VARIOS
  (`files=[(path, name)...]`, `files_count`, `workdir`) a la espera de eleccion (ADR-0004).
- **Chat session** (`chat_sessions[chat_id]`) — estado del menu de formatos del bot:
  `{url, title, formats, is_image, images_pending?}`.
- **Images pending** — carrusel de 2-9 imagenes descargado en Telegram esperando que el
  usuario elija sueltas/ZIP/cancelar; TTL de 30 min (ADR-0004).
- **Download token** (`download_tokens[token]`) — enlace de un solo uso `{path, filename}`
  para archivos >49 MB en Telegram; servido por `/dl/<token>` y consumido en
  `/dl/<token>/download`. ADR-0006 define su consumo atomico y exclusivo.
- **ACL** (`data/acl.json`) — usuarios de Telegram aprobados, con flag `blocked`.
- **Web codes** (`data/web_codes.json`) — codigos hex de 8 chars para acceder a la UI web;
  los de Telegram son de 6 chars y pasan por `pending_codes` hasta que el admin los aprueba.
- **Cookies** — Netscape `cookies.txt`; resolucion: `COOKIES_FROM_BROWSER` >
  `data/cookies_admin.txt` > `COOKIES_FILE`. Compartidas por ambos motores; ADR-0005 reserva su
  administracion exclusivamente para el panel admin.
- **Actor** — propietario autenticado de un job web o usuario de Telegram que inicio una sesion.
  ADR-0005 define que solo ese actor puede consultar o consumir el resultado asociado.
- **Extractor** — componente que interpreta un enlace de una plataforma para identificar y obtener su contenido multimedia.
- **Compatibilidad de un enlace** — capacidad de ReClip para leer sus metadatos y descargar el tipo de contenido solicitado.
- **Actualizacion de extractores** — cambio deliberado de los componentes que interpretan enlaces para recuperar o mantener la compatibilidad con las plataformas.

### Relaciones y ejemplo

- La **Compatibilidad de un enlace** depende de sus **Extractores** y de las condiciones de acceso a la plataforma.
- Una **Actualizacion de extractores** puede recuperar la **Compatibilidad de un enlace** que antes funcionaba.

> **Usuario:** «El video se reproduce en YouTube sin iniciar sesion; ¿es compatible con ReClip?»
> **Desarrollador:** «La reproduccion en el navegador confirma su disponibilidad desde esa conexion, pero la compatibilidad de ReClip exige poder leerlo y descargarlo desde su propia conexion.»

## Formatos de descarga

- `video` — mejor video+audio fusionado a MP4 (o formato elegido por chips de calidad).
- `audio` — extraccion a MP3 via ffmpeg.
- `image` — gallery-dl; 1 archivo = original; 2-9 = eleccion sueltas/ZIP; >= 10 = ZIP
  (`IMAGE_ZIP_MIN_FILES`).

## Flujos principales

### Web

1. POST `/api/info` -> metadatos + `formats[]` + `is_image`.
2. POST `/api/download` -> `job_id`; hilo en background ejecuta `run_download()`.
3. Frontend polla GET `/api/status/<job_id>` cada 1s.
4. Al terminar, GET `/api/file/<job_id>` streamea el archivo y lo elimina.

### Telegram

1. Usuario envia URL -> `fetch_video_info`; si no hay media -> `is_image` (ADR-0003).
2. Bot muestra menu: calidades + "Audio MP3", o boton unico "Imagen" si `is_image`.
3. Callback `dl|best` / `dl|audio` / `dl|f|<id>` / `dl|image` -> `telegram_send_download()`.
4. Con `dl|image`: 1 -> directo; 2-9 -> menu `img|loose` / `img|zip` / `img|cancel`;
   >= 10 -> ZIP (ADR-0004).
5. Envio por `telegram_send_file()`: <=49 MB documento; >49 MB token de un solo uso y enlace
   publico (requiere `RECLIP_BASE_URL`).

### Objetivo de seguridad y recursos

Los siguientes contratos se aplicaran al implementar ADR-0005, ADR-0006 y ADR-0007:

1. Toda URL se valida como destino HTTP(S) publico antes de invocar un extractor (ADR-0005).
2. Las mutaciones web requieren sesion autorizada y token CSRF; los errores al usuario no exponen
   stderr ni rutas internas.
3. La cola limita los trabajos activos por actor y globalmente; todos los trabajos y artefactos
   terminales caducan y se limpian (ADR-0006).
4. Un callback Telegram comprueba ACL, chat privado, usuario iniciador y TTL antes de ejecutar una
   descarga (ADR-0005, ADR-0007).

### Deteccion de imagenes (ADR-0003)

- Error de yt-dlp tipo "no video formats" -> imagen.
- Info sin formatos con `vcodec`/`acodec` reales ni extension multimedia -> imagen.
- Playlist donde TODAS las entradas carecen de media -> imagen; una entrada con video -> flujo
  normal de video.

## Invariantes actuales

- `/health` supervisa web y runtime Telegram; el supervisor del contenedor provoca recuperacion
  con `unless-stopped` ante fallos internos persistentes ([HEALTH.md](HEALTH.md)).

- Los archivos servidos se borran tras la entrega (`stream_and_delete`); los pendientes de
  eleccion (web y bot) se barren a los 30 min por `cleanup_pass()`.
- Escritura atomica de JSON (tmp + replace) bajo locks de threading.
- Sin comentarios en el codigo Python; strings de UI en espanol.
- Descargas limitadas a 5 min por subprocess; log de descargas capped a 200 entradas.

## Invariantes objetivo de hardening

Estos contratos entran en vigor junto con la implementacion de ADR-0005, ADR-0006 y ADR-0007:

- Ninguna URL no publica llega a yt-dlp ni gallery-dl; ningun job se sirve a un actor distinto de
  su propietario.
- Todo job, token, error y archivo parcial tiene TTL y limpieza centralizada.
- Las transiciones que consumen trabajos, archivos de carrusel y tokens son atomicas.
- Mientras el estado sea local, hay una unica instancia propietaria del token Telegram y un unico
  worker con ese estado.
- La escritura de JSON usa un bloqueo compatible con el modelo de despliegue elegido.
