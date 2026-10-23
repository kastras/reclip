# Salud y recuperacion automatica

ReClip sigue desplegado como una sola instancia y un solo worker Gunicorn. El bot comparte
el proceso con Flask; un fallo del hilo de Telegram no implica que la web haya dejado de funcionar.

## Comprobaciones

`GET /health` es publico y no expone tokens, chats, enlaces ni mensajes de error internos.
Devuelve HTTP 200 si el runtime sigue operativo y HTTP 503 ante fallos internos.
La respuesta incluye `status`, `web` y `telegram`; no debe cachearse.

| Telegram | Significado | HTTP |
| --- | --- | --- |
| `disabled` | No hay token configurado; funciona solo la web | 200 |
| `ok` | Hilo, bucle y polling operativos | 200 |
| `connection_error` | El polling sigue intentandolo, pero Telegram/red falla | 200 |
| `starting` | El bot todavia no ha terminado de arrancar | 503 |
| `thread_stopped` | Hilo ausente o terminado, incluida dependencia ausente con token | 503 |
| `loop_stalled` | El bucle no actualiza su latido desde hace mas de 60 segundos | 503 |
| `polling_stopped` | Application o Updater detenido | 503 |
| `polling_stalled` | No termina ninguna peticion getUpdates desde hace mas de 120 segundos | 503 |
| `polling_error` | Error de polling distinto de red, por ejemplo otro bot con el mismo token | 503 |
| `handler_stalled` | Un mensaje/callback lleva mas de 900 segundos procesandose | 503 |

El latido se actualiza cada 5 segundos dentro del bucle del bot. Las respuestas vacias de
`getUpdates` tambien actualizan el estado: no hace falta que alguien envie un mensaje.
Los errores de red mantienen el runtime vivo mientras los intentos siguen completandose.
Un conflicto por token duplicado necesita corregir la segunda instancia; reiniciar no elimina
esa causa y los logs de polling permiten identificarla.

El procesamiento sigue siendo secuencial. Una descarga puede retrasar otras respuestas sin
que el bot este averiado. `TELEGRAM_HANDLER_TIMEOUT` ajusta el limite en segundos (defecto 900),
por encima de los 300 segundos permitidos a cada descarga y con margen para enviar archivos.
No se cambian las reglas de descarte de actualizaciones pendientes en esta entrega.

## Reinicio en Docker y Portainer

Docker comprueba la salud cada 30 segundos, con timeout de 10 segundos, tres fallos y un
margen inicial de 90 segundos. Un healthcheck por si solo no reinicia contenedores Docker standalone.

El entrypoint ejecuta `tools/runtime.py` como PID 1 cuando el comando es Gunicorn. Este supervisor
arranca Gunicorn en su propio grupo de procesos y consulta el mismo endpoint, con timeout de
5 segundos, tras un margen inicial de 90 segundos. Tres fallos consecutivos provocan:

1. Log del estado que fallo y del motivo de reinicio.
2. SIGTERM al grupo de Gunicorn; tras 10 segundos sin terminar, SIGKILL.
3. Salida del supervisor con codigo 1.
4. Reinicio del contenedor por `restart: unless-stopped`.

Un resultado sano reinicia el contador de fallos. Una parada manual recibe SIGTERM, detiene
Gunicorn y sale normalmente. Los comandos auxiliares distintos de Gunicorn siguen ejecutandose
directamente, sin supervisar una web que no han arrancado. No se requiere socket Docker ni
privilegios adicionales en ReClip.

El intervalo efectivo del supervisor suma el tiempo de la peticion y aproximadamente un segundo
de control. Un bloqueo tarda normalmente entre dos y cuatro minutos en recuperarse, segun su tipo.
Si el bot falla durante el arranque, el supervisor permite 90 segundos antes de contar fallos.

## Verificar y diagnosticar

```bash
docker inspect reclip --format '{{json .State.Health}}'
docker exec reclip python /app/tools/runtime.py check
docker logs --since 30m reclip
```

Portainer muestra `healthy`/`unhealthy`. Los logs del supervisor contienen `Runtime health failed`
y `Runtime unhealthy; stopping container for automatic restart`.

El reinicio pierde jobs, menus y tokens que solo viven en memoria e interrumpe las descargas activas.
ACL, cookies y codigos persistidos en los volumenes permanecen disponibles. El detector supervisa
el runtime, no garantiza que cada extractor pueda descargar cada enlace ni que Telegram entregue
cada mensaje. Las pruebas de fallos se hacen en contenedores aislados sin token de produccion.

La imagen nueva debe pasar `tools/release.py check` y desplegarse por identificador exacto,
actualizando tambien el Compose del stack de Portainer, segun [DEPENDENCIES.md](DEPENDENCIES.md).

## Validacion del 2026-10-11 y estado de despliegue

- Las 151 pruebas pasan dentro de la imagen candidata Python 3.12, incluidas 13 de runtime/salud.
- Un contenedor aislado, sin token ni volumenes de produccion, pasa a `healthy` con el entrypoint real.
- En otro contenedor aislado se congela el grupo de Gunicorn con SIGSTOP. El supervisor detecta
  tres fallos, termina el contenedor y Docker lo reinicia; se verifica `RestartCount=1` y salud recuperada.
  Esta prueba usa intervalos acelerados y `on-failure:1` para limitarla a un reinicio.
- pip-audit no encuentra vulnerabilidades; Trivy no tiene avisos bloqueantes bajo las excepciones
  previamente autorizadas. El analisis nativo bloquea cinco avisos nuevos de FFmpeg:
  CVE-2026-107675, CVE-2026-107676, CVE-2026-107677, CVE-2026-107678 y CVE-2026-107696.
- En ese primer analisis no se genera `approval.json` y no se despliega en produccion.
  Posteriormente el usuario autoriza aceptar temporalmente los cinco riesgos nativos; la politica
  acotada se documenta en [DEPENDENCIES.md](DEPENDENCIES.md). El despliegue requiere un nuevo analisis.

El candidato es `reclip:health-20261011`, con identificador
`sha256:bd45e30ab67156f6808bf417080cb595f87c6cec8a44df9e535fdb305863407b`.
Ese identificador corresponde al candidato inicial bloqueado, no a la imagen posterior con
las excepciones autorizadas. La copia del servidor esta en `/home/kastras/reclip-release-20261011`; sus informes estan
en `reports/`, con copia local en `reports/reports-health-20261011/`.

### Despliegue completado

Tras la aceptacion individual de los cinco avisos, el nuevo analisis pasa con **156 pruebas**,
pip-audit sin vulnerabilidades, Trivy sin avisos bloqueantes bajo las excepciones existentes y
cinco registros nativos `risk_accepted`. La imagen desplegada es:

`sha256:cb220991db31085475b0203375941ecb046a5e665b8a85fabedcb813d59cbef4`

Se actualiza el stack `videos-youtube-bot` y se persiste ese identificador en
`/data/compose/70/stack.env`. El Compose contiene healthcheck y `restart: unless-stopped`;
su copia anterior es `/data/compose/70/docker-compose-portainer.before-health-20261011.yaml`.
La imagen anterior se registra en `deployment.json`, conservando volumenes y red.

La verificacion real confirma Docker `healthy`, `/health` con `status`, `web` y `telegram` en
`ok`, pagina de acceso HTTP 200, restricciones runtime y supervisor PID 1 operativos.
Los informes aprobados estan en `/home/kastras/reclip-release-20261011/reports-approved/`,
con copia local en `reports/reports-health-approved-20261011/`.
