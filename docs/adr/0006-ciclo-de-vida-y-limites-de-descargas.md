# ADR-0006: Ciclo de vida acotado para trabajos y archivos

- **Estado:** Aceptado
- **Fecha:** 2026-09-16

## Contexto

Cada descarga web crea actualmente un hilo y un subprocess sin un limite global. Los jobs normales,
los fallidos, los archivos grandes entregados por enlace y los restos parciales no tienen una
caducidad uniforme. Esto permite que el disco, CPU, ancho de banda y memoria crezcan sin limite.

Los archivos temporales tambien pueden ser leidos o borrados simultaneamente por una respuesta de
descarga, el hilo de limpieza y otra peticion. Un enlace de un solo uso no es realmente de un solo
uso si dos peticiones llegan antes de que termine el streaming.

## Decision

ReClip modela toda descarga como un trabajo con propietario, fecha de creacion, fecha de ultima
actualizacion, estado terminal y artefactos asociados.

- Los estados son `queued`, `downloading`, `done`, `error`, `expired` y `consumed`.
- Un ejecutor con cola y concurrencia global configurable sustituye la creacion ilimitada de hilos.
  Tambien se aplica un maximo de trabajos activos por actor y limites configurables de tamano de
  archivo y espacio libre minimo.
- Cada trabajo y token se protege con su lock de estado. Las transiciones que consumen un archivo,
  un indice de carrusel o un token son atomicas.
- Todo estado terminal tiene TTL. La limpieza elimina el trabajo, los archivos, directorios de
  imagenes y tokens vencidos, incluidos resultados de video/audio, errores y restos parciales.
- Un token de archivo grande se reserva y elimina del conjunto disponible antes de empezar el
  streaming. Una segunda peticion recibe 404; si el streaming falla, el archivo se limpia de todos
  modos.
- Al alcanzar un limite, las APIs responden `429` o `503` con un mensaje recuperable y el bot
  informa de que la cola esta llena. Nunca se inicia un subprocess fuera de la cola.

Los valores iniciales se exponen por entorno: concurrencia global, trabajos activos por actor, TTL
de trabajo, TTL de token, limite de tamano y umbral de espacio libre. Los valores concretos se
definiran tras medir el host donde se despliegue ReClip.

## Consecuencias

- Positivo: consumo predecible de recursos, limpieza consistente y semantica real de enlace de un
  solo uso.
- Negativo: una descarga puede esperar en cola o ser rechazada temporalmente; hay mas estados que
  mostrar en el frontend.
- Neutro: se conserva el contrato de carruseles pequenos: cada indice se consume una sola vez y el
  ZIP contiene solo los archivos aun no consumidos.
