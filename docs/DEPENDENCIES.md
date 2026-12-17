# Dependencias y despliegue de ReClip

La politica acordada esta en [ADR-0008](adr/0008-dependencias-verificadas-y-despliegue-controlado.md).
Este documento describe el procedimiento operativo; el glosario de medios sigue en [CONTEXT.md](CONTEXT.md).

## Archivos y responsabilidades

| Archivo | Responsabilidad |
| --- | --- |
| `requirements.in` | Dependencias directas de la aplicacion |
| `requirements.txt` | Versiones y hashes aprobados de todas las dependencias Python |
| `requirements-tools.in` / `.txt` | Herramientas de resolucion y analisis, separadas del runtime |
| `Dockerfile` | Python y Deno por digest, ffmpeg y paquetes Python bloqueados |
| `tools/ffmpeg.json` / `build_ffmpeg.py` | Fuente, hash, configuracion y compilacion aislada de FFmpeg |
| `tools/native.py` | Inventario de binarios y revision de avisos de FFmpeg compilado |
| `tools/security-exceptions.json` / `security.py` | Excepciones aprobadas, caducidad y comprobaciones de sus condiciones |
| `tools/media_smoke.py` | Descarga real de video y extraccion MP3 sin bot |
| `Dockerfile.tools` | Entorno aislado para pip-tools y pip-audit |
| `tools/images.json` | Digests de Trivy y Compose para Portainer |
| `tools/release.py` | Preparacion, analisis y despliegue manual |
| `.github/workflows/dependency-proposal.yml` | Propuestas semanales, analisis de PR y ejecucion manual |
| `.github/dependabot.yml` | Propuestas de actualizacion de imagenes y acciones |

Se requiere Docker, Docker Compose y Python 3 en el host para ejecutar el flujo. Las herramientas
de analisis y la resolucion se ejecutan en Python 3.12 dentro de Docker. No instalar los analizadores
en el contenedor de produccion.

## Preparar una propuesta

```bash
python3 tools/release.py lock --upgrade
git diff -- requirements.txt requirements-tools.txt
```

Sin `--upgrade`, se regenera el bloqueo conservando las versiones existentes compatibles.
Revisar nuevos nombres de paquetes, origen, mantenedores y notas de version; prestar especial
atencion a nuevas dependencias indirectas. Si no es urgente, dejar unos dias entre la publicacion
y el despliegue da tiempo a que aparezcan incidentes, aunque no garantiza seguridad.

Para cambiar las versiones de las herramientas, editar `requirements-tools.in` y regenerar los
bloqueos usando la herramienta actualmente revisada. Los cambios de base de Python deben aplicarse
tanto a `Dockerfile` como a `Dockerfile.tools`; revisar tambien los digests de Deno y Trivy.

GitHub programa propuestas los lunes a las 07:23 UTC. Los artefactos contienen el diff, los
bloqueos propuestos y los resultados; incluso un candidato bloqueado conserva informes.
Para activar esa programacion hay que publicar los workflows en la rama predeterminada del
repositorio y habilitar Actions/Dependabot. No hay acceso ni credenciales del servidor en GitHub.

## Construir y analizar en el servidor de destino

```bash
python3 tools/release.py check --image reclip:candidate
```

El comando audita el bloqueo Python sin instalarlo en el analizador, construye con hashes y
solo ruedas binarias, ejecuta los tests sin red ni bot y analiza la imagen exportada con Trivy.
La imagen no se entrega al analizador mediante un socket Docker. El archivo temporal de imagen
se elimina al terminar; las bases de vulnerabilidades se mantienen actualizadas en una cache.

Se generan `reports/pip-audit.json`, `reports/trivy.json` y `reports/tests.log`.
Tambien se genera `reports/native.json`, con version, fuente, hashes de FFmpeg/ffprobe,
decodificadores y resultado individual de los avisos del proveedor. La compilacion manual
no se considera cubierta simplemente porque Trivy ya no encuentre el paquete Debian ffmpeg.
`reports/security.json` conserva los avisos aceptados y bloqueantes, las condiciones comprobadas,
la caducidad y el identificador exacto de la imagen. Los informes originales de Trivy conservan
todos los hallazgos, incluidos los cubiertos por excepciones.
`reports/approval.json` solo aparece si se cumple toda la politica. Un nuevo intento elimina
primero una aprobacion anterior para evitar reutilizar un resultado obsoleto si falla un analizador.

Bloquean el candidato:

- Cualquier vulnerabilidad Python o paquete omitido por pip-audit.
- Avisos HIGH/CRITICAL de Trivy sin una excepcion individual valida; los CRITICAL nunca se exceptuan.
- Avisos pendientes de FFmpeg nativo, inventario incoherente o proveedor no disponible.
- FFmpeg admite exclusivamente las excepciones individuales vigentes de `native_ffmpeg` en
  `tools/security-exceptions.json`; nuevos CVE, fuentes/versiones distintas o correcciones disponibles bloquean.
- Excepciones caducadas, cambios de paquete/version, correcciones disponibles o perdida de sus condiciones.
- Tests fallidos, errores de red del analizador o informes incompletos.

El bloqueo no significa que se haya detectado malware ni que cada CVE sea explotable en ReClip.
Los hallazgos requieren revision: comprobar paquete, alcance y recomendacion del proveedor.
No eliminar avisos ni relajar el umbral para conseguir un resultado verde sin decidirlo expresamente.

### Excepciones autorizadas el 2026-10-06

El usuario aprobo los ocho CVE de la imagen base enumerados en `tools/security-exceptions.json`,
con paquetes y versiones exactos, razon individual y condiciones comunes verificables.
Caducan el **2026-10-13 a las 08:55:14 UTC**. No se renuevan al construir ni al regenerar bloqueos.
La politica impide plazos mayores de siete dias; cualquier nueva revision necesita una decision
explicita antes de cambiar la fecha o el alcance.

Las condiciones incluyen UID/GID 1000, ausencia de capacidades efectivas/permitidas/disponibles,
`no-new-privileges`, fstab sin entradas, ausencia de infocmp, systemd-homed, Archive::Tar y socket
Docker. `infocmp` se retira del sistema de archivos, conservando el paquete esencial ncurses-bin;
esa diferencia explica que Trivy siga asociando el CVE al paquete aunque el ejecutable ya no exista.

Compose debe declarar `user: 1000:1000`, `cap_drop: [ALL]` y `no-new-privileges:true`.
Se rechazan privilegios, dispositivos/grupos adicionales, namespaces del host, volumenes con
opciones privilegiadas y montajes ajenos a los directorios de datos/descargas. El despliegue vuelve
a comprobar estas condiciones en la configuracion y dentro del contenedor real antes de registrar
el resultado. El estado se liga al identificador de imagen y a hashes de la politica y los informes.

La caducidad bloquea nuevas aprobaciones y despliegues, incluso con informes tecnicos aun vigentes.
La continuidad del servicio ya arrancado requiere que el operador revise las excepciones antes
de esa fecha; el vencimiento no es un mecanismo de apagado automatico.

### Aceptacion de riesgos FFmpeg el 2026-10-11

El usuario autorizo obviar los cinco avisos nativos que bloqueaban el despliegue del healthcheck.
Se registraron individualmente como `risk_accepted`, no como corregidos: CVE-2026-107675,
CVE-2026-107676, CVE-2026-107677, CVE-2026-107678 y CVE-2026-107696. La autorizacion original
caducaba el **2026-10-18 a las 17:04:13 UTC**.
Se comprueba tanto durante el analisis como al desplegar; no se renueva al construir.

FFmpeg no escucha un puerto publico, pero procesa medios obtenidos de enlaces de usuarios.
La ausencia de exposicion directa no elimina los riesgos de metadatos/MP4/manifiestos manipulados.
El protocolo SFTP/libssh no existe en el binario comprobado; los otros avisos se aceptaron como
riesgo residual, con subprocess limitado y runtime sin privilegios. No se desactivo el auditor
nativo ni se modifico la caducidad del **2026-10-13** de las excepciones anteriores del sistema.

La politica y los informes se ligan por hash a la imagen exacta. Un aviso nuevo o una correccion
disponible vuelve a bloquear; las aceptaciones permanecen visibles en `native.json` y el log.

### Renovacion de FFmpeg y nuevo CVE el 2026-10-23

El usuario autorizo obviar los avisos de FFmpeg. Se renovaron individualmente las cinco excepciones
anteriores y se agrego CVE-2025-52290, una posible denegacion de servicio al procesar H.264
manipulado. El tracker Debian marca este CVE abierto y sin version corregida. Las seis excepciones
siguen limitadas a FFmpeg 9.0.2 y al hash de fuente fijado; caducan el **2026-10-30 a las 15:57:43
UTC**. Se mantienen visibles como riesgos aceptados, no corregidos, y se comprueban durante analisis
y despliegue.

### Renovacion de excepciones Debian el 2026-10-23

El usuario autorizo renovar por siete dias las mismas ocho excepciones HIGH de la imagen base,
manteniendo CVE, grupos/versiones de paquetes, justificaciones y condiciones verificables. La nueva
caducidad es **2026-10-30 a las 16:08:42 UTC**. La renovacion no cubre CVE nuevos, versiones nuevas,
hallazgos CRITICAL ni condiciones de runtime perdidas. La imagen base Python se actualizo a
`python:3.12-slim` digest `sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704`;
los ocho hallazgos siguen en Debian 13.7 sin `FixedVersion` en Trivy y sujetos a sus excepciones.

El analisis del 2026-10-23 tambien encontro CVE-2026-111497 en Brotli 1.2.0 y GHSA-6q48-6c7w-9gw2
en certifi 2026.7.22. Se actualizaron selectivamente a Brotli 1.2.1 y certifi 2026.10.23 con
hashes generados por pip-compile; el pip-audit posterior no encontro vulnerabilidades.

## Actualizar FFmpeg

FFmpeg 9.0.2 se compila en una etapa separada con autodeteccion de librerias desactivada.
Se mantienen codecs y formatos nativos, TLS mediante OpenSSL y MP3 mediante LAME.
No se incorporan las dependencias graficas, libxml2, librsvg, cJSON o bibliotecas de captura
del paquete general de Debian. La entrega de imagenes originales sigue usando gallery-dl.

El archivo fuente oficial se comprobo contra su firma OpenPGP y la huella
`FCF986EA15E6E293A5644F10B4322F04D67658D8`; cada construccion comprueba el SHA-256 fijado
en `tools/ffmpeg.json` antes de ejecutar configure o make. Para actualizar, verificar la firma
de la nueva entrega segun [FFmpeg](https://ffmpeg.org/download.html#release-verification),
revisar sus cambios y modificar version, URL y hash en ese archivo.

`debian_security_version` es una correspondencia revisada con la primera entrega Debian de
esa fuente upstream (`7:9.0.2-1`), no un paquete Debian instalado ni una version que se pueda
incrementar para silenciar avisos. Revisar la correspondencia al actualizar: los parches propios
de una revision Debian posterior no se presuponen incluidos en nuestro tarball.
El analizador consulta la rama sid del tracker como referencia de correcciones, sin instalar
paquetes de sid. Un nuevo aviso abierto, desconocido o corregido en una version posterior bloquea.

El decodificador DVD de subtitulos se excluye de la compilacion por CVE-2026-6385 y porque no
forma parte de las descargas ofrecidas. Esa exclusion solo se admite cuando el analizador confirma
que `dvdsub` no existe entre los decodificadores del binario. No es una aceptacion del fallo.

Tras construir, verificar desde un contenedor temporal sin volumenes ni secretos de produccion:

```bash
docker run --rm --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges:true \
  --network bridge -e TELEGRAM_BOT_TOKEN= --entrypoint python \
  reclip:candidate tools/media_smoke.py 'https://www.youtube.com/watch?v=sgvvfI23F_U'
```

La herramienta confirma pistas de video/audio, MP3, duracion y tamaño, y elimina sus archivos
temporales. La revision y los resultados del 2026-10-06 estan en [SECURITY-2026-10-06.md](SECURITY-2026-10-06.md).

## Aprobar y desplegar

Consultar `image_id` en `reports/approval.json` y revisar los informes. El identificador es el
contenido exacto de la imagen local, no una etiqueta mutable. La aprobacion tecnica caduca a las
48 horas; pasado ese plazo volver a ejecutar `check` con las bases actuales.

```bash
python3 tools/release.py deploy --approve-image sha256:IDENTIFICADOR_COMPLETO
```

Este paso es la aprobacion manual. Comprueba la evidencia y que Compose utilice exactamente esa
imagen, despliega con `--no-build --pull never` y guarda `RECLIP_IMAGE` en `.env`. Se mantiene
la configuracion del servicio, sus volumenes y una sola instancia. `reports/deployment.json`
registra el resultado y la imagen anterior; verificar web y un enlace real tras desplegar.

El archivo `docker-compose-portainer.yaml` construye la imagen desde el contexto del stack
en cada despliegue (`pull_policy: build`). Por tanto, este archivo no selecciona la imagen
verificada mediante `RECLIP_IMAGE` y no es compatible directamente con el comando de despliegue
controlado siguiente. Construir desde Portainer no equivale a analizar ni aprobar la imagen.
Para mantener el despliegue controlado es necesario usar un Compose que seleccione la imagen
aprobada, como el archivo del stack de produccion descrito a continuacion.

Para el servidor Portainer con un Compose que seleccione `RECLIP_IMAGE`, ejecutar desde un checkout o copia revisada en el host:

```bash
python3 tools/release.py deploy \
  --approve-image sha256:IDENTIFICADOR_COMPLETO \
  --compose /data/compose/70/docker-compose-portainer.yaml \
  --env-file /data/compose/70/stack.env \
  --project videos-youtube-bot \
  --portainer-volume portainer_portainer_data
```

Antes de la primera migracion, copiar la configuracion Compose actualizada a ese stack.
El comando ejecuta Compose desde una herramienta fijada por digest con acceso al volumen de
Portainer; una vez desplegado, guarda la seleccion en `stack.env` para futuras recreaciones.
En el stack de produccion descrito, no reconstruir ni repullar automaticamente: usa exclusivamente
la imagen seleccionada. La primera migracion se completo el 2026-10-06; el stack de produccion utiliza
la imagen aprobada y el arranque nuevo sin instalaciones ni actualizaciones de paquetes.

La copia preparada en el servidor se conserva en `/home/kastras/reclip-release-20261006`;
sus informes estan en `reports/` y tambien se han copiado al directorio `reports/` del proyecto
local. No contiene el archivo de entorno ni las cookies de produccion.

Los informes del candidato con FFmpeg 9.0.2 estan en `reports-ffmpeg/` en esa copia del servidor
y en `reports/reports-ffmpeg/` localmente. Ese candidato redujo los CVE HIGH/CRITICAL de 47 a 8
y permanecio bloqueado hasta la autorizacion de excepciones. El candidato endurecido y desplegado
conserva sus informes en `reports-guarded/` en el servidor y `reports/reports-guarded/` localmente:
incluyen `approval.json`, `deployment.json` y pruebas reales antes y despues de la migracion.

El Compose anterior se conserva en
`/data/compose/70/docker-compose-portainer.before-guarded-20261006.yaml` dentro del volumen
de Portainer. El despliegue mantuvo los volumenes `videos-youtube-bot_data` y
`videos-youtube-bot_downloads`, la red `exterior` y el entorno original.

El 2026-10-11 se despliega el healthcheck y supervisor Telegram descritos en [HEALTH.md](HEALTH.md),
con la imagen `sha256:cb220991db31085475b0203375941ecb046a5e665b8a85fabedcb813d59cbef4`.
La nueva copia revisada del servidor es `/home/kastras/reclip-release-20261011`, con informes
en `reports-approved/` (localmente `reports/reports-health-approved-20261011/`). El primer candidato
bloqueado se conserva por separado en `reports/`. La imagen efectiva y el healthcheck quedan
persistidos en el stack original; no hay que reconstruirlo ni descargar otra imagen desde Portainer.

## Rollback

Conservar las imagenes locales aprobadas y `deployment.json`; no hacer prune de esas imagenes.
El rollback es una decision manual a `previous_image_id`, conservando los mismos volumenes.
Seleccionar ese identificador en `RECLIP_IMAGE` y recrear exclusivamente `reclip` con
`docker compose up -d --no-build --pull never reclip`, usando el archivo de entorno, el Compose
y el proyecto originales. En Portainer, modificar solo `RECLIP_IMAGE` en el entorno del stack y
recrearlo sin reconstruccion ni pull. Registrar el motivo y revisar los avisos vigentes de esa
imagen: volver a una version funcional no elimina sus vulnerabilidades.

No iniciar un segundo bot durante la comprobacion. Para probar las funciones desde otro proceso
de Python, vaciar `TELEGRAM_BOT_TOKEN` antes de importar `app`.

## Limites y mantenimiento

Los hashes y los digests previenen sustituciones respecto del artefacto seleccionado; no
certifican la fiabilidad de su autor. Los escaneres cubren vulnerabilidades conocidas, no un
analisis exhaustivo de codigo malicioso. Revisar tambien las propias herramientas de seguridad.
Las actualizaciones urgentes de extractores pasan por el mismo flujo, sin esperar al lunes.

La instalacion local con `reclip.sh` exige Python 3.12, ffmpeg y Deno, y usa el bloqueo y sus
hashes. La instalacion local por si sola no equivale a un despliegue Docker analizado.
`RECLIP_NO_UPDATE` ya no tiene efecto; los scripts nuevos no actualizan versiones al arrancar.
