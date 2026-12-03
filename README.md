# GovernanceAIAdvisor

**Saber cuánto cuesta usar asistentes de código en un ticket y decidir qué hacer antes de que arranque la siguiente sesión.**

Diseñé GovernanceAIAdvisor para equipos que usan **Claude Code y Codex** y quieren entender dónde se acumula el coste, no sólo cuánto marcó el total del mes. El proyecto relaciona la sesión con el ticket de la rama Git, lee el consumo observado en **Langfuse** y muestra qué parte no pudo atribuir. Después puedes comparar lo registrado con un presupuesto y decidir cuándo avisar o impedir un nuevo lanzamiento.

[Ver un ejemplo](#un-ticket-dos-presupuestos) · [Arrancar en local](#arrancar-en-local) · [Consultar el alcance](#qué-hace-y-qué-necesita)

![El lanzador añade el ticket de la rama Git a la telemetría de Claude Code o Codex que registra Langfuse. El proyecto muestra coste observado y cobertura. Jira y Trello son conectores opcionales.](docs/media/atribucion.es.svg)

*Esquema de la implementación. No es una captura de una cuenta real.*

## Un ticket, dos presupuestos

Imagina la rama **`feat/DEMO-42-exportar-resumen`**. El lanzador puede adjuntar **DEMO-42** a la sesión. En este **ejemplo ficticio**, el ticket lleva **18 USD de un presupuesto de 20 USD** y el proyecto **95 de 100 USD** en el mismo periodo. Son dos límites distintos: la aplicación evalúa los que correspondan, aunque una sesión por sí sola parezca tener margen.

![Ejemplo ficticio: ticket con 18 de 20 USD y proyecto con 95 de 100 USD. Una fuente no disponible no equivale a coste cero. La política actúa antes de iniciar la sesión.](docs/media/decision.es.svg)

*Ilustración con ramas y cifras ficticias; no es una captura ni un presupuesto de cliente.*

Si no se identifica el ticket, los datos quedan **sin atribuir**. Si falta telemetría o no se puede leer su fuente, la vista no presenta ese fallo como cero gasto. Ambas distinciones importan antes de usar un total para decidir qué regla aplicar.

## Qué hace y qué necesita

| Capacidad | Qué puedes esperar |
|---|---|
| **Atribución y cobertura** | Para sesiones iniciadas mediante el lanzador, extrae cuando puede la clave del ticket y añade el contexto a la telemetría. La vista usa datos de tu proyecto Langfuse. Sin configurar esa fuente no aparecen cifras de demostración como si fueran gasto. |
| **Presupuestos y decisión** | Compara el gasto registrado con reglas de presupuesto y aplica la política configurada antes de iniciar la sesión. Puede avisar o bloquear según la regla. No pone un límite a una sesión que ya está en marcha ni controla sesiones fuera del lanzador. |
| **Panel y configuración** | Puedes instalar y abrir la interfaz en local sin cuenta externa. El servidor administrativo local requiere su propia contraseña. Las preferencias de operación se guardan desde **Configuration**; las variables de entorno prevalecen y la interfaz las muestra como fijas. |
| **Jira y Trello** | Adaptadores opcionales para llevar información al gestor de tickets. No son la fuente del coste. Las actualizaciones requieren configurar el conector, aportar tus propias credenciales y solicitar una sincronización con escritura. |

El gasto registrado sirve para explicar y revisar decisiones. **No sustituye una factura.** No se publican datos de clientes, políticas internas ni cifras de ahorro.

## Arrancar en local

**Requisitos comprobados:** Linux, Python 3.11 o superior, Bash y Git. No necesitas Docker, un registro privado de paquetes ni credenciales de Langfuse, Jira o Trello para abrir y configurar la instalación local. Desde la raíz de tu copia autorizada:

```bash
bash installers/linux/install.sh install --component ui --component server --no-service --no-start
export PATH="$HOME/.local/bin:$PATH"
read -rsp "Contraseña inicial de administración: " GOVAI_ADMIN_PASSWORD; echo
export GOVAI_ADMIN_PASSWORD
govai server serve
```

El servidor escucha en **`http://127.0.0.1:4490`**. En el primer inicio crea `admin@local` con la contraseña que introdujiste. Inicia sesión y usa **Configuration** para revisar la configuración inicial.

En otra terminal, inicia el panel local:

```bash
export PATH="$HOME/.local/bin:$PATH"
govai ui serve
```

Abre **`http://127.0.0.1:4390`**. Antes de configurar Langfuse, la vista de costes debe aparecer como no disponible. Es una forma de comprobar que funciona el arranque sin confundir la falta de datos con una cifra de gasto.

### Conectar tus servicios sólo si los necesitas

- **Langfuse:** configura tu propio proyecto para alimentar las vistas de costes. Guarda las claves en tu perfil privado, nunca en el repositorio. Los archivos de [ejemplo](examples/) son sintéticos y no contienen credenciales válidas.
- **Agente:** si quieres probar el lanzador con tu instalación de Codex o Claude Code, puedes seleccionar el componente `agent` del instalador con `--client codex` o `--client claude`. Revisa los cambios propuestos en el perfil de la CLI antes de activarlos.
- **Jira/Trello:** configura únicamente el conector que quieras usar. Con el conector ya preparado, revisa qué cambios propondría mediante `govai sync --dry-run` antes de solicitar una actualización real. La prueba local anterior no escribe en ninguna de esas plataformas.

El runtime se instala fuera de la copia del repositorio. Para diagnosticar esa instalación, el proyecto incluye `govai doctor --json`. Para retirar los componentes locales conservando la configuración del usuario por defecto:

```bash
bash installers/linux/uninstall.sh --component ui --component server --no-service
```

## Validación técnica y límites

La validación comunicada de esta versión corresponde a **Linux** con datos de prueba. La presencia de adaptadores para otros sistemas no acredita que se hayan probado en esa versión. La atribución, los presupuestos y las reglas de lanzamiento no establecen ahorro medido, conciliación con facturas ni adopción en producción.

Hay además un [piloto TLS separado](docs/PQC_PILOT.md), realizado en Linux aislado con Nginx y OpenSSL. El modo estricto negoció **TLS 1.3 con X25519MLKEM768** en los dos tramos TLS probados, rechazó la negociación clásica en modo estricto y permitió verificar la vuelta a X25519. El tramo final hacia la aplicación siguió siendo HTTP en loopback. El piloto no acredita seguridad poscuántica de los certificados RSA temporales, los datos almacenados, las conexiones SaaS ni un entorno de producción.

[Seguridad](SECURITY.md) · [Ejemplos sintéticos](examples/) · [Piloto TLS y reproducción](docs/PQC_PILOT.md) · [Licencia MIT](LICENSE) · [Avisos de terceros](THIRD_PARTY_NOTICES.md)
