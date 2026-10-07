# ADR-0008: Dependencias verificadas y despliegue controlado

**Estado:** Aceptado e implementado; primera migracion de produccion completada con excepciones temporales autorizadas.
**Fecha:** 2026-10-06.

ReClip necesita renovar sus extractores cuando las plataformas cambian, pero actualizar paquetes al arrancar permite incorporar codigo no revisado y altera una imagen que ya habia sido probada. Se sustituyen esas actualizaciones por propuestas periodicas y despliegues manuales de la imagen exacta que supero el analisis; esta decision modifica exclusivamente la politica de actualizacion de ADR-0007.

## Decision

- Las dependencias directas se declaran en `requirements.in`; las directas e indirectas se fijan con versiones y hashes en `requirements.txt`, incluidos Gunicorn y EJS compatible con yt-dlp.
- La resolucion y el analisis utilizan herramientas separadas de la aplicacion, tambien bloqueadas con hashes; se admiten solamente ruedas binarias desde PyPI para evitar ejecutar compilaciones de paquetes fuente.
- Las imagenes de Python, Deno, Trivy y la herramienta Compose de Portainer se identifican por digest; las acciones de GitHub se fijan por SHA completo.
- El arranque no instala ni actualiza paquetes. `RECLIP_NO_UPDATE` deja de controlar el comportamiento porque las actualizaciones al iniciar desaparecen.
- Cada candidato se analiza con pip-audit y Trivy y ejecuta los tests en un contenedor sin red ni token de Telegram. Los analizadores no reciben cookies, secretos de produccion ni el socket Docker; el despliegue necesita acceso al daemon por su propia naturaleza.
- La politica inicial bloquea cualquier vulnerabilidad conocida de Python, paquetes no auditados, cualquier aviso HIGH/CRITICAL de la imagen, errores de los analizadores y fallos de los tests. Los avisos sin parche tambien bloquean; no hay excepciones implicitas ni `ignore-unfixed`.
- El resultado apto registra el identificador de contenido de la imagen y hashes de los informes, con validez de 48 horas. Un operador debe aprobar explicitamente ese identificador; Compose usa esa imagen local sin reconstruir ni descargar otra.
- GitHub prepara propuestas semanales con un diff e informes como artefactos, y Dependabot propone cambios de imagenes/acciones. Ninguno despliega ni fusiona cambios automaticamente. Una propuesta generada fuera del servidor se vuelve a analizar al construir el candidato en el servidor.
- La seleccion aprobada se conserva en el archivo de entorno de Compose; se registra la imagen anterior para rollback, manteniendo una sola instancia del bot.

## Alternativas y consecuencias

Actualizar al arrancar recuperaba compatibilidad rapidamente, pero daba entrada directa a versiones nuevas. Congelar indefinidamente reduciria los cambios y acabaria rompiendo los extractores. Preparar propuestas y aprobar despliegues permite revisar cambios manteniendo una via rapida de actualizacion cuando un sitio deja de funcionar.

Los hashes acreditan que se recibe el archivo seleccionado, no que sea benigno; pip-audit y Trivy detectan vulnerabilidades conocidas, no certifican la ausencia de malware. La procedencia y los cambios de nuevas dependencias, herramientas e imagenes siguen requiriendo revision humana. Los informes locales son evidencia operativa, no una firma criptografica ni una frontera de seguridad frente a quien administra Docker.

Fijar la base no fija todos los paquetes instalados desde los repositorios Debian. Por eso se analiza y despliega el mismo artefacto final, sin prometer construcciones identicas bit a bit. Los avisos de severidad menor permanecen en el informe para revision.

## Primera comprobacion

El candidato del 2026-10-06 supera pip-audit, 123 tests y una prueba del arranque y la pagina de acceso. Trivy 0.75.0 identifica 213 asociaciones paquete/aviso HIGH/CRITICAL, correspondientes a 47 CVE distintos, sin parche indicado: 212 asociaciones HIGH y una CRITICAL (`CVE-2026-6653`, libxml2). La nueva imagen no se despliega mientras incumpla la politica: cualquier cambio de umbral o excepcion concreta requiere una decision explicita y documentada.

## Enmienda: FFmpeg reducido y con inventario propio

La revision de los 47 CVE encuentra correcciones upstream que aun no estan disponibles en Debian 13 estable. Se compila FFmpeg 9.0.2 desde la fuente oficial verificada mediante OpenPGP y fijada por SHA-256. La etapa de compilacion no se incorpora al runtime; las dependencias externas se limitan a OpenSSL y LAME. Se conservan los codecs y formatos nativos necesarios para copiar pistas de video y extraer audio, sin incorporar las dependencias graficas del paquete general.

Los binarios compilados no se consideran auditados por la ausencia del paquete ffmpeg en Trivy. Un informe nativo separado conserva fuente, configuracion, hashes y decodificadores; consulta los avisos del tracker Debian contra una correspondencia de version revisada para ese tarball. La correspondencia no presume parches propios de revisiones Debian posteriores. Los avisos pendientes o la imposibilidad de completar esta comprobacion bloquean el candidato; el informe y la especificacion nativa quedan vinculados a la aprobacion.

Se desactiva el decodificador DVD de subtitulos por CVE-2026-6385, ajeno a las opciones de descarga ofrecidas, y se comprueba su ausencia real en cada analisis. La eliminacion del componente vulnerable no autoriza ignorar ese CVE si vuelve a incorporarse.

El candidato reducido supera 128 tests y descargas reales de video H264/Opus y audio MP3. Trivy pasa de 213 asociaciones y 47 CVE HIGH/CRITICAL a 44 asociaciones y 8 CVE HIGH, sin CRITICAL. La migracion sigue bloqueada: esta enmienda no activa excepciones para los paquetes de la imagen base. La evidencia y las posibles mitigaciones estan en [la revision de seguridad](../SECURITY-2026-10-06.md).

## Enmienda: excepciones individuales con caducidad y condiciones

Tras revisar los ocho avisos restantes, el usuario autoriza expresamente excepciones de siete dias condicionadas a retirar infocmp y verificar las restricciones de privilegios antes de desplegar. La aprobacion se registra en `tools/security-exceptions.json` y caduca el 2026-10-13 a las 08:55:14 UTC. Cada entrada identifica CVE, paquetes/versiones y razon; no se exceptuan otros hallazgos ni CRITICAL, y un parche disponible vuelve a bloquear.

Se exige UID/GID 1000, capacidades vacias, no-new-privileges, fstab vacio y ausencia de los componentes implicados en las excepciones por componente ausente. Compose y el contenedor real se validan antes y despues del despliegue; no se admiten privilegios, dispositivos/grupos adicionales, namespaces del host o montajes ajenos a datos/descargas. Las excepciones y su evidencia quedan vinculadas a la imagen exacta y sus informes. Cambios de politica, version, evidencia o caducidad invalidan la aprobacion.

El ejecutable infocmp se elimina sin forzar la retirada de ncurses-bin, declarado esencial por Debian. Los avisos siguen visibles en Trivy; la excepcion depende de comprobar la ausencia efectiva del ejecutable vulnerable.

El candidato endurecido supera 137 tests, pip-audit, analisis nativo y descargas reales de video/MP3 bajo esas condiciones. Se despliega la imagen `sha256:012daa4b8e1ba5cd23f4f242246b7357bfccbd49f14fee927ab29f068a96350b`, con 44 asociaciones HIGH cubiertas por ocho excepciones y cero hallazgos bloqueantes. Se conservan configuracion, volumenes y la imagen anterior para rollback; el arranque de produccion deja de instalar o actualizar paquetes.

Esta aceptacion temporal no convierte los CVE en corregidos ni habilita renovaciones automaticas. Su vencimiento bloquea nuevas aprobaciones/despliegues y requiere revision del operador; no detiene automaticamente un servicio ya arrancado.
