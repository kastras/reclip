# ADR-0005: Frontera de seguridad y autorizacion de descargas

- **Estado:** Aceptado
- **Fecha:** 2026-09-16

## Contexto

ReClip ejecuta extractores externos sobre URLs aportadas por usuarios web autenticados y usuarios
de Telegram aprobados. Esas URLs, los metadatos devueltos por los extractores y los botones de
Telegram son entradas no confiables. Ademas, el panel permite modificar ACL, codigos web y cookies
compartidas que dan acceso a servicios como Instagram.

La implementacion actual no separa suficientemente esos privilegios: un callback antiguo puede
seguir activo tras bloquear a un usuario, las cookies compartidas se pueden configurar desde un
chat aprobado y las operaciones web que modifican estado no cuentan con proteccion CSRF.

## Decision

La siguiente fase establece estas fronteras:

1. **URL de descarga valida**: toda URL se valida antes de invocar yt-dlp o gallery-dl. Solo se
   aceptan URLs HTTP(S) publicas, sin credenciales embebidas ni destinos localhost, link-local,
   privados, multicast o reservados. La validacion se aplica en `/api/info`, `/api/playlist`,
   `/api/download` y en el bot, antes de crear una sesion o trabajo.
2. **Autorizacion por actor**: cada job web guarda un identificador estable del usuario/sesion que
   lo creo. Estado, archivos individuales y ZIP se sirven solo a ese propietario. Los callbacks de
   Telegram comprueban de nuevo que el chat siga aprobado y que el usuario que pulsa el boton sea
   quien inicio la sesion. El bot se limita a chats privados.
3. **Privilegios administrativos**: solo la sesion admin puede crear, modificar o eliminar las
   cookies compartidas. `/cookies` deja de aceptar contenido de cookies por Telegram. Los codigos
   web pasan a tener caducidad, longitud criptografica suficiente y limite de usos configurable.
4. **Sesion y peticiones web**: `SECRET_KEY` y `ADMIN_PASSWORD` son obligatorios fuera de
   desarrollo. Las operaciones que cambian estado usan token CSRF; las APIs JSON requieren el mismo
   token en cabecera. Las cookies de sesion se marcan `HttpOnly`, `SameSite=Lax` y `Secure` cuando
   la instancia se publica por HTTPS.
5. **Errores y metadatos externos**: los detalles de subprocess se registran en servidor y al
   usuario se le devuelve un error estable. La UI trata titulo, URL de miniatura, etiqueta y
   `format_id` como datos no confiables y no los interpola como HTML ejecutable.

La cabecera `X-Forwarded-For` solo se honra cuando se configure explicitamente una lista de proxies
confiables; en cualquier otro caso se usa la direccion remota de la conexion.

## Consecuencias

- Positivo: se reduce el acceso involuntario a la red privada, el secuestro de jobs y la alteracion
  de cookies compartidas; bloquear un usuario tiene efecto inmediato.
- Negativo: algunos enlaces validos pero no publicos dejaran de funcionar; los clientes web tendran
  que enviar el token CSRF en las llamadas POST.
- Neutro: la validacion de URL es una defensa de aplicacion. Si ReClip se expone a usuarios no
  confiables, el despliegue debe complementar esta medida con reglas de red que impidan el acceso
  saliente a redes privadas.
