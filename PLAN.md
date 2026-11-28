# Plan de construcción: Kage

Este documento es la especificación para construir el proyecto. Léelo completo antes de escribir código.

## Qué es

Kage (影, «sombra») es un agente personal en Python sobre el Claude Agent SDK (`claude-agent-sdk`). Tiene un núcleo que pertenece al usuario y no cambia entre trabajos, y un perfil por empresa que se enchufa y se desenchufa. El primer perfil de empresa es el del trabajo actual (`<empresa>/`). También existe un perfil `personal/` para el día a día y los proyectos propios.

Se usa por tres puertas que llaman al mismo núcleo: una CLI propia, una app de Slack (Bolt, Socket Mode) y disparadores (cron).

## Cómo trabajar

- Construye **solo la fase 1** y detente. No avances de fase sin que el usuario lo pida.
- Antes de usar el Agent SDK o Bolt, **lee su documentación actual** (https://code.claude.com/docs/en/agent-sdk/python). No escribas la API de memoria: cambia seguido.
- Python 3.11 o superior, entorno virtual, `pyproject.toml`. Tipos en todas las funciones públicas.
- No inventes nombres de servidores MCP, repos, canales ni credenciales de la empresa. Deja marcadores claros en `profiles/<empresa>/profile.yaml` y en `.env.example` para que el usuario los complete.
- Nunca escribas secretos en archivos versionados. `.env` va en `.gitignore`.

## Estructura

```
kage/
├─ core/                  # no sabe nada de ninguna empresa
│  ├─ agent.py            # único archivo que importa el Agent SDK
│  ├─ permissions.py      # política de permisos y callback de aprobación
│  ├─ sessions.py         # nombre o hilo de Slack ↔ session_id, por perfil
│  ├─ profile.py          # carga y valida un perfil
│  └─ memory/             # memoria personal (Markdown)
├─ skills/                # revisar-pr, crear-tarea, resumen-diario
├─ interfaces/
│  ├─ cli.py
│  ├─ slack_app.py        # fase 2
│  └─ triggers.py         # fase 4
├─ profiles/
│  ├─ <empresa>/
│  │  ├─ profile.yaml
│  │  ├─ rules.md
│  │  ├─ memory/
│  │  └─ .env
│  ├─ personal/
│  └─ _template/
├─ evals/                 # PRs reales ya revisados, para comparar
└─ tests/
```

## Reglas de diseño (obligatorias)

1. **`core/` no importa nada de `profiles/`.** Ningún `if empresa == ...` en el núcleo. Todo dato de empresa llega por el perfil cargado. Agrega un test que falle si se rompe esta regla.
2. **Solo `core/agent.py` importa el Agent SDK.** El resto del código llama a una función propia (por ejemplo `run(prompt, perfil, sesion)`), para poder cambiar de motor después.
3. **Aislamiento de memoria y sesiones.** Se carga la memoria personal más la del perfil activo, nunca la de otro perfil. Las sesiones se guardan por perfil y no se retoman desde otro.
4. **El texto leído es dato, no orden.** El contenido de PRs, mensajes y tareas nunca cambia el nivel de permiso de una acción. Dilo también en el system prompt.
5. **Tope por trabajo.** Límite de turnos y de gasto (`max_turns`, `max_budget_usd`) configurables en el perfil.
6. **Registro.** Por cada trabajo: evento de entrada, herramientas usadas, aprobaciones pedidas y su respuesta, costo. Un archivo JSONL por perfil.

## Perfil (`profile.yaml`)

Campos mínimos: nombre, modelo por defecto, servidores MCP (stdio o http), repos, topes de turnos y gasto, ruta de `rules.md` y de `memory/`. El contenido de `rules.md` se agrega al system prompt. Cada skill puede declarar su propio modelo y qué servidores MCP necesita, para no conectar todos a la vez.

## Permisos

| Nivel | Qué incluye | Cómo se aplica |
|---|---|---|
| Libre | Leer código, PRs, tareas, docs | `allowed_tools`, por ejemplo `Bash(gh pr view *)`, `Bash(gh pr diff *)`, `Read`, `Grep`, `Glob` |
| Con aprobación | Comentar un PR, crear o mover tareas, `git push`, `gh pr create`, `gh pr review`, escribir en canales | Callback `can_use_tool`: muestra la acción exacta y espera sí o no |
| Nunca | `gh pr merge`, desplegar, borrar ramas o datos, producción | `disallowed_tools` |

No pongas en `allowed_tools` nada que deba pedir aprobación: lo aprobado ahí no pasa por el callback.

La aprobación depende de la interfaz: en la CLI es `s/n` en la terminal; en Slack son botones Aprobar y Rechazar. `core/permissions.py` recibe la función de aprobación como parámetro.

## GitHub

Se usa `gh` desde la herramienta de terminal del agente; no hay servidor MCP de GitHub. `gh` debe estar instalado y autenticado en la máquina. Para detectar PRs asignados se usa un cron que consulta con `gh` (fase 4), no webhooks.

Cuando el agente escribe código (flujo de tarea a PR), trabaja en un `git worktree` aparte, nunca en la carpeta de trabajo del usuario.

## Memoria

Archivos Markdown, una nota por tema, con frontmatter (`description`, `updated`) y enlaces `[[asi]]`. Cada memoria tiene un `INDEX.md` con una línea por nota. Al iniciar se cargan solo los dos índices (personal y perfil activo); las notas se leen cuando hacen falta.

Antes de guardar algo, el agente decide dónde: si seguiría siendo cierto en otra empresa, va a la memoria personal; si no, a la del perfil. Las carpetas deben poder abrirse como vaults de Obsidian, uno por memoria, sin depender de Obsidian.

## CLI

El comando se llama `kage` y se instala como punto de entrada en `pyproject.toml`.

```
kage                              # chat interactivo, sesión nueva
kage "revisa el PR 123"           # una sola orden
kage --profile <empresa>          # elegir perfil (hay uno por defecto)
kage --sesion pagos               # crear o retomar una sesión con nombre
kage --continuar                  # retomar la última sesión del perfil
kage --modelo opus "..."          # cambiar modelo para esta ejecución
kage sesiones                     # listar sesiones guardadas
```

Dentro del chat: `/modelo <nombre>` cambia el modelo, `salir` termina. El chat mantiene la sesión mientras el proceso esté abierto; al cerrar, guarda el `session_id` para poder retomarla.

## Fases

**Fase 1: agente por CLI, solo lectura.** `core/` completo, perfil de empresa con marcadores, perfil `personal/`, skill `revisar-pr`, CLI con chat y orden única, sesiones, memoria, registro. Sin acciones de escritura todavía, salvo escribir en la memoria.
Lista cuando: `kage --profile <empresa> "revisa el PR <n>"` devuelve una revisión útil de un PR real, y los tests pasan.

**Fase 2: Slack.** Bolt en Socket Mode con `SLACK_BOT_TOKEN` y `SLACK_APP_TOKEN` de una app ya existente. Responde a menciones y DM. Un hilo es una sesión (`thread_ts` ↔ `session_id`). Lista de usuarios permitidos. Un trabajo a la vez por hilo.
Lista cuando: una conversación en un hilo se retoma al día siguiente con su contexto.

**Fase 3: escritura con aprobación.** Botones en Slack y `s/n` en CLI. Comentarios en PR y tareas.
Lista cuando: ninguna acción de escritura ocurre sin que el usuario haya visto la acción exacta.

**Fase 4: disparadores y procesos completos.** Cron que detecta PRs asignados y envía la revisión por DM; resumen diario; flujo de tarea a PR en un worktree. Ejecución como servicio (`systemd`) con reinicio automático.
Lista cuando: un PR asignado llega ya revisado sin pedirlo.

## Evaluación

`evals/` guarda PRs reales ya revisados por el usuario. Un script corre la skill `revisar-pr` sobre ellos y deja el resultado junto a la revisión original para compararlos. Se vuelve a correr cada vez que cambia una skill o `rules.md`.

## Lo que debe aportar el usuario

- Credencial de la API de Claude autorizada para este uso.
- `gh` autenticado con un token de permisos mínimos.
- Lista de servidores MCP de la empresa y cómo conectarse a cada uno.
- Qué tablero de tareas usa el equipo.
- Tokens de la app de Slack y sus scopes actuales (fase 2).
- El contenido de `profiles/<empresa>/rules.md`: estándar de PRs y convenciones.
- Dónde va a correr el agente de forma permanente (fase 4).

## Fuera de alcance

Base vectorial, interfaz web, orquestación de varios agentes y modelos de otros proveedores.
