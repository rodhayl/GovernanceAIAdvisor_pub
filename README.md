# GovernanceAIAdvisor

[Read in English](README.en.md)

**Atribuye el coste observado de asistentes de código al trabajo que lo generó y decide qué hacer antes de la siguiente sesión.**

Diseñé GovernanceAIAdvisor para equipos que usan Claude Code y Codex y quieren responder tres preguntas: **¿cuánto gastamos en IA?, ¿qué entregamos a cambio?, ¿ampliamos, ajustamos o frenamos?** El lanzador intenta identificar el ticket de la rama Git. La aplicación lee la telemetría y el coste observado de Langfuse y muestra el gasto por ticket, proyecto y periodo con su cobertura. El ticket no identificado queda sin atribuir; si la fuente no se puede leer, no presenta cero como resultado.

[Ejemplo de decisión](#ejemplo-sintético-de-decisión) · [Arranque local](#arranque-local) · [Qué se validó](#qué-se-validó-y-qué-no)

## Ejemplo sintético de decisión

Dos periodos de igual duración y capacidad, con mezcla de trabajo, criterios de aceptación y cobertura comparables. Los importes son ficticios.

| | Base | Siguiente periodo |
| --- | ---: | ---: |
| Coste de IA observado | 1.000 € | 1.500 € (+50%) |
| Tickets comparables aceptados | 100 | 120 (+20% de ritmo aproximado) |
| Coste de IA observado por ticket | 10 € | 12,50 € (+25%) |

![Ejemplo ficticio de coste observado y recuento comparable de entregas.](docs/media/coste-productividad.es.svg)

Aunque salen más entregas, aumenta el coste IA por unidad: `1,50 ÷ 1,20 = 1,25`. Si el ritmo se queda en 100 tickets, cuesta 15 € por entrega; si baja a 80 durante la adaptación, 18,75 €. Una mejora posterior sólo se acredita volviendo a medir. Revisa antes el valor entregado, tiempo de revisión, defectos, reaperturas, mezcla de trabajo y capacidad. No es una medición de coste total, ahorro, ROI ni efecto causal de la IA.

## Qué conecta y qué no sustituye

| Parte | Qué puedes esperar |
| --- | --- |
| **Consumo y cobertura** | Claude Code o Codex pasan por el lanzador compatible. Langfuse es la fuente de coste. La cobertura se calcula sobre las trazas observadas, no sobre todo el trabajo. No confundas ausencia de atribución, ausencia de precio y fallo de fuente. |
| **Resultados opcionales** | Jira y Trello pueden aportar estados e historial cuando se configuran y mapean. El cruce por ticket permite comparar completados, tiempos, reaperturas y defectos vinculados con su cobertura. Un ticket «Done» no certifica por sí solo aceptación, valor o despliegue. |
| **Política antes de arrancar** | Las reglas activadas pueden avisar, pedir confirmación, ajustar el modelo configurado o bloquear. No fijan un tope dentro de una sesión iniciada ni gobiernan otros lanzadores. |

No uses el panel como factura. Para valorar el resultado de negocio hacen falta el criterio de aceptación del equipo, sus datos de calidad y capacidad y los costes fuera de la telemetría.

## Arranque local

Requisitos: Linux, Python 3.11 o superior, Bash y Git. No hacen falta Docker ni credenciales de servicios externos para abrir y configurar la instalación local. Desde la raíz de tu copia autorizada:

```bash
bash installers/linux/install.sh install --component ui --component server --no-service --no-start
export PATH="$HOME/.local/bin:$PATH"
read -rsp "Contraseña inicial de administración: " GOVAI_ADMIN_PASSWORD; echo
export GOVAI_ADMIN_PASSWORD
govai server serve
```

El servidor escucha en `127.0.0.1:4490`. En el primer inicio crea `admin@local` con esa contraseña. Inicia sesión y usa **Configuration**; las variables de entorno prevalecen y sus valores fijos se indican en la interfaz.

En otra terminal, inicia el panel local:

```bash
export PATH="$HOME/.local/bin:$PATH"
govai ui serve
```

El panel local abre en `127.0.0.1:4390`. Sin configurar Langfuse, las cifras de coste se muestran como no disponibles. Conecta tu proyecto de Langfuse sólo si necesitas lectura de costes; configura Jira/Trello sólo si necesitas sus datos. Conserva credenciales en tu perfil privado. Para activar un agente compatible, revisa los cambios de perfil del instalador antes de usar `--component agent --client codex` o `--client claude`. Para cualquier actualización en un gestor de tickets, revisa primero `govai sync --dry-run` una vez configurado el conector.

Diagnóstico: `govai doctor --json`. Para retirar los componentes locales y conservar la configuración por defecto:

```bash
bash installers/linux/uninstall.sh --component ui --component server --no-service
```

## Qué se validó y qué no

La validación comunicada corresponde a Linux aislado y datos sintéticos. No acredita uso con SaaS real, ahorros, conciliación con facturas ni adopción en producción. La presencia de otros adaptadores no acredita ensayos en esos sistemas. El [piloto TLS separado](docs/PQC_PILOT.md) no acredita protección poscuántica de certificados, almacenamiento, SaaS o producción; el último salto a la aplicación quedó en HTTP de loopback.

[Seguridad](SECURITY.md) · [Ejemplos sintéticos](examples/) · [Licencia MIT](LICENSE) · [Avisos de terceros](THIRD_PARTY_NOTICES.md)

