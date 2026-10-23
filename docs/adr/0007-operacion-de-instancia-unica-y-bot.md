# ADR-0007: Operacion de instancia unica y entrega de actualizaciones Telegram

- **Estado:** Aceptado
- **Fecha:** 2026-09-16

## Contexto

Los jobs, tokens, codigos pendientes y sesiones de chat viven en memoria del proceso. El bot usa
long polling, que admite una sola conexion `getUpdates` por token. Ejecutar mas de un worker Gunicorn
o mas de un contenedor con el mismo token divide el estado y provoca conflictos de Telegram.

Ademas, el bot inicia hoy el polling con `drop_pending_updates=True`; los mensajes enviados mientras
el servicio estaba apagado se descartan, aunque pueden ser solicitudes de descarga validas.

## Decision

Mientras el estado siga en memoria, ReClip se despliega como **una unica instancia y un unico worker
web**. Esa instancia es la unica propietaria del token de Telegram. Compose y la documentacion deben
hacerlo explicito; no se escala horizontalmente ni se inicia otro contenedor con el mismo token.

La siguiente implementacion separa la responsabilidad de arranque mediante modos configurables:

- `web`: sirve Flask y la API.
- `bot`: ejecuta el polling y el cleanup singleton.
- `all`: modo simple para desarrollo, con ambas responsabilidades en un unico proceso.

En produccion se usaran servicios `web` y `bot` separados, pero ambos compartirian un almacenamiento
transaccional antes de habilitar varios workers. Hasta entonces, la configuracion soportada mantiene
un solo proceso `all` o un par `web`/`bot` con almacenamiento comun introducido en la misma fase.

El descarte de actualizaciones pendientes pasa a ser configurable. Por defecto se conservan las
actualizaciones, pero los callbacks se validan contra su sesion y TTL para que un boton antiguo no
inicie una descarga. Se anade un endpoint `/health` que informa de web, cola y bot sin exponer
secretos, junto con un `healthcheck` de Compose.

Las versiones efectivas de yt-dlp y gallery-dl se registran al arrancar. ADR-0008 sustituye la opcion
de actualizacion automatica al iniciar por actualizaciones preparadas, analizadas y desplegadas
explicitamente; las demas decisiones de este ADR permanecen vigentes.

## Consecuencias

### Implementacion de salud y recuperacion (2026-10-11)

Se mantiene por ahora el runtime conjunto y un solo worker. `/health` y los healthchecks de Docker
y Compose supervisan el hilo, el latido del bucle, el progreso de getUpdates y la duracion del handler.
Un supervisor PID 1 termina el contenedor ante tres fallos internos consecutivos; `unless-stopped`
lo reinicia, sin acceso al socket Docker. Los fallos temporales de red se muestran como degradacion
sin reiniciar mientras el polling siga reintentando. Los limites, estados y consecuencias se describen
en [HEALTH.md](../HEALTH.md). La separacion de modos y el cambio de descarte de pendientes siguen
siendo trabajo futuro y no forman parte de esta implementacion.

- Positivo: se evita que dos procesos compitan por el bot y el estado queda preparado para separar
  responsabilidades sin cambiar los flujos de usuario.
- Negativo: no se puede escalar horizontalmente hasta mover el estado compartido fuera de memoria.
- Neutro: conservar actualizaciones pendientes puede procesar mensajes atrasados; los TTL y la
  autorizacion de callbacks determinan cuales siguen siendo validos.
