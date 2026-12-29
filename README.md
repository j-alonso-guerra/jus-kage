# Kage (影)

Agente personal en Python sobre el [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/python).
Tiene un núcleo que es tuyo y no cambia entre trabajos, y un perfil por empresa que se
enchufa y se desenchufa. Se usa por tres puertas que llaman al mismo núcleo: la terminal,
Slack y los disparadores.

**Estado: las cuatro fases de [PLAN.md](PLAN.md).** Agente por CLI y por Slack, con escritura
bajo aprobación, disparadores, servicio (systemd o launchd) y flujo de tarea a PR en un
taller aparte.

## Qué hace

| Le pides | Qué pasa |
|---|---|
| `revisa el PR acme-inc/api#123` | Lee el PR, el código alrededor y las tareas, y entrega una revisión lista para decidir |
| `crea una tarea para el reintento de cobros` | Arma la tarea o el issue y te lo muestra antes de crearlo |
| `resumen diario` | Qué espera tu revisión, cómo van tus PRs, tus tareas y dónde te mencionaron |
| `implementa la tarea 41` | Cambia el código en una copia aparte, hace los commits y abre el PR como borrador |
| `arregla lo que comentaron en el PR 7` | Lo mismo, sobre la rama de un PR que ya existe |
| Cualquier otra cosa | Chat libre con lo que el perfil le deja leer |

Y sin que se lo pidas, si lo activas: los PRs donde te piden revisión llegan ya revisados por
mensaje directo, y cada mañana llega el resumen del día.

Lo que sostiene todo lo anterior:

- **Lee sin preguntar y escribe con tu permiso.** Antes de comentar un PR, crear una tarea o
  subir una rama ves la acción exacta y decides.
- **Hay cosas que no hace nunca**: fusionar, desplegar, borrar ramas o datos, forzar un push.
- **No toca tus carpetas.** Cuando cambia código lo hace en un taller, un `git worktree`
  aparte con su propia rama.
- **Lo que lee es dato, no orden.** Un PR o un mensaje que traiga instrucciones para el
  agente no cambia lo que el agente puede hacer.
- **Cada empresa en su carpeta.** La memoria, las reglas, los secretos y el estado de un
  perfil no se mezclan con los de otro ni salen de la máquina.

## Índice

- [Primeros pasos](#primeros-pasos)
- [Uso](#uso)
- [Perfiles](#perfiles)
- [Permisos](#permisos)
- [Slack](#slack)
- [Talleres: de una tarea a un PR](#talleres-de-una-tarea-a-un-pr)
- [Disparadores](#disparadores)
- [Servicio](#servicio)
- [Memoria](#memoria)
- [Skills](#skills)
- [Evaluación](#evaluación)
- [Varias máquinas](#varias-máquinas)
- [Problemas frecuentes](#problemas-frecuentes)
- [Desarrollo](#desarrollo)

## Primeros pasos

### Requisitos

- Python 3.11 o superior y [uv](https://docs.astral.sh/uv/).
- `git` y [`gh`](https://cli.github.com/) autenticado (`gh auth status`). Kage habla con
  GitHub solo a través de `gh`.
- Una credencial del modelo. Sin `ANTHROPIC_API_KEY`, el motor usa la sesión de Claude Code
  de la máquina; para correr como [servicio](#servicio) conviene una credencial propia y
  autorizada para ese uso, en el `.env` del perfil.
- `bash`, aunque no sea tu shell: si la máquina lo tiene, los comandos del agente corren en
  él.

### Instalación

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
uv tool install --editable .          # deja el comando `kage` en ~/.local/bin
```

Sin el último paso, el comando es `.venv/bin/kage`.

### La primera orden

```bash
kage perfiles      # qué perfiles hay y cuál es el de por defecto
kage estado        # qué le falta al perfil: cada `COMPLETAR` pendiente
```

1. Abre `profiles/personal/profile.yaml` y completa lo que `kage estado` señale. Lo que más
   cambia el resultado es `repos` (qué código puede leer) y `github.default_repo` (a qué
   repo se refiere «el PR 123»).
2. Si el perfil necesita secretos, copia el ejemplo y rellénalo:
   `cp profiles/personal/.env.example profiles/personal/.env`.
3. Pide algo que solo lea:

   ```bash
   kage "revisa el PR <dueño>/<repo>#<n>"
   ```

De ahí en adelante, cada cosa es opcional y tiene su sección: [Slack](#slack) para hablarle
desde el chat, [talleres](#talleres-de-una-tarea-a-un-pr) para que cambie código,
[disparadores](#disparadores) para que trabaje solo y [servicio](#servicio) para dejarlo
encendido.

## Uso

```bash
kage                                   # chat interactivo, sesión nueva
kage "revisa el PR acme-inc/api#123"   # una sola orden
kage --profile personal "..."          # elegir perfil
kage --sesion pagos                    # crear o retomar una sesión con nombre
kage --continuar                       # retomar la última sesión del perfil
kage --modelo sonnet "..."             # cambiar de modelo para esta ejecución
kage sesiones                          # listar sesiones guardadas
kage perfiles                          # listar perfiles
kage estado                            # cambios por traer o subir, y pendientes del perfil
kage mcp                               # probar los servidores MCP del perfil
kage mcp --detalle [servidor…]         # y ver el nivel de permiso de cada herramienta
kage slack --probar                    # comprobar tokens, permisos y conexión con Slack
kage slack                             # atender menciones y mensajes directos (ver Slack)
kage disparadores                      # qué disparadores tiene el perfil y cuándo corrieron
kage disparar prs-asignados            # correr un disparador ahora
kage servicio [instalar|quitar]        # dejar `kage slack` corriendo como servicio
```

El chat se abre con el logo de Kage en píxeles y pone `影 Kage · <perfil>` como título de la
pestaña; al salir vuelve el que había. Con `NO_COLOR`, o si la ventana es muy angosta, en vez
del logo sale una línea con los mismos datos.

Dentro del chat:

- `/modelo <nombre>` cambia el modelo y `salir` termina.
- Ctrl-C interrumpe el trabajo en curso sin cerrar el chat.
- Una orden que empieza con `/revisar-pr` usa esa [skill](#skills) aunque no coincida con
  sus disparadores.
- Cuando una acción escribe fuera de la memoria (comentar un PR, crear una tarea), Kage
  muestra la acción exacta y espera un sí o un no. Lo cuenta la sección
  [Permisos](#permisos).

El perfil que se usa es, por este orden: el de `--profile`, el de `$KAGE_PROFILE`, el de
`kage.local.yaml` y el de `kage.yaml`. `$KAGE_HOME` apunta a otra instalación de Kage (por
defecto, la carpeta que contiene `core/`).

## Perfiles

Un perfil es una carpeta en `profiles/`. Borrarla lo desenchufa, con su memoria, sus
evaluaciones, sus secretos y su estado. Para crear uno:

```bash
cp -R profiles/_template profiles/<nombre>   # y cambia `name` en profile.yaml
```

| Archivo | Qué lleva |
|---|---|
| `profile.yaml` | La configuración: modelo, topes, qué puede leer, repos, servidores MCP, permisos, Slack y disparadores |
| `rules.md` | Las reglas del perfil (estándar de PRs, convenciones). Se añaden al mensaje de sistema |
| `memory/` | La [memoria](#memoria) que solo vale en ese perfil |
| `evals/` | Los casos de [evaluación](#evaluación) |
| `.env` | Los secretos. No se versiona; hay un `.env.example` de partida |
| `state/` | Sesiones, registro de trabajos, talleres y lo que recuerdan los disparadores. No se versiona |

Lo que se configura en `profile.yaml`, con todos los campos comentados en
[profiles/_template/profile.yaml](profiles/_template/profile.yaml):

| Clave | Para qué |
|---|---|
| `model`, `effort` | Modelo por defecto (alias o id completo) y esfuerzo |
| `limits` | Tope de turnos y de gasto por trabajo |
| `rules`, `context` | Archivos que se añaden al mensaje de sistema |
| `read_dirs` | Directorios que el agente puede leer |
| `github` | Organización y repo por defecto, identidad de los commits, ramas protegidas |
| `repos` | Los repos del perfil: nombre, `github: dueño/repo`, `path` del clon |
| `mcp_servers` | Servidores MCP y el nivel de cada herramienta |
| `permissions` | Herramientas del motor, reglas extra y [escrituras libres](#escrituras-libres) |
| `skills` | Lo que este perfil cambia de una skill (modelo, servidores, topes) |
| `slack` | Quién puede darle órdenes y cómo se comporta en Slack |
| `triggers` | Los [disparadores](#disparadores) |

Una clave desconocida o un valor fuera de rango no se ignora: el perfil no carga y el error
dice dónde está.

### Servidores MCP

Cada servidor reparte sus herramientas en los tres niveles: `allow` (libre), `deny` (nunca)
y el resto pide aprobación. Los que tienen `default: true` se conectan en el chat libre; los
demás, cuando una skill los pide por nombre o por etiqueta (`tags`).

Los secretos se escriben como `${VARIABLE}` y se definen en el `.env` del perfil. Kage los
resuelve y se los pasa al motor en un archivo temporal con permisos 600 que borra al terminar
el trabajo, para que no aparezcan en la línea de comandos ni en el entorno de los comandos
que lanza el agente.

Un servidor que entra con OAuth reutiliza la sesión de Claude Code si en el perfil tiene el
mismo nombre y la misma URL que en `~/.claude.json`. Si aparece como `needs-auth`, vuelve a
iniciar sesión desde Claude Code con `/mcp`.

Si Claude Code ya usa esos servidores, `python scripts/import_mcp_secrets.py <perfil>` copia
sus secretos al `.env` del perfil sin imprimirlos ni pisar los que ya estén.

## Permisos

| Nivel | Qué incluye | Cómo se aplica |
|---|---|---|
| Libre | Leer código, PRs, tareas y docs. Escribir dentro de un taller. Las escrituras que el perfil deje libres | Reglas `allowed_tools` más `Policy.classify` |
| Con aprobación | Lo demás que escribe fuera de la memoria | Callback `can_use_tool` → función de aprobación |
| Nunca | Fusionar, desplegar, borrar ramas o datos, producción | `disallowed_tools` más un hook que corre antes de cada acción |

### Aprobaciones

Ninguna acción de nivel «con aprobación» se ejecuta sin que la persona haya visto la acción
exacta: el comando completo, o la herramienta con cada uno de sus argumentos.

- **En la terminal.** Kage muestra la acción y pregunta `¿Ejecutar? [s/N]`. Solo `s`, `sí`,
  `y` o `yes` aprueban. Cualquier otra cosa rechaza, y si escribes algo más («mejor como
  comentario») le llega al agente como el motivo. Lo que hubieras tecleado antes de ver la
  pregunta se descarta.
- **En Slack.** Quien dio la orden recibe la acción con los botones **Aprobar** y
  **Rechazar**, y solo esa persona puede pulsarlos. En un mensaje directo llegan al mismo
  hilo. Si la orden se dio en un canal, llegan por mensaje directo, para que lo que se va a
  ejecutar no quede publicado en el canal. Sin respuesta en `slack.approval_timeout_minutes`
  (30 por defecto), la acción se da por rechazada.
- **Sin nadie delante** (una tubería, un cron, un disparador, una evaluación) no hay a
  quién preguntar: esas acciones se rechazan y el agente entrega el comando para que lo
  ejecutes tú. En esos trabajos tampoco hay talleres: no se escribe nada sin preguntar.

Lo que hace que una aprobación valga lo que dice:

- Los caracteres de control, los de ancho cero y los que invierten la dirección del texto se
  muestran como `\uXXXX`. En una terminal podrían borrar o tapar parte de un comando.
- Una acción que no cabe entera en un mensaje de Slack (9 000 caracteres) se rechaza sin
  preguntar, y el agente tiene que acortarla o dividirla.
- Una aprobación vale para una acción y no se recuerda. Un botón ya usado, caducado o de un
  proceso anterior no aprueba nada.
- Si un comando lleva algo que el shell ejecutaría o expandiría por su cuenta (`$(…)`,
  acentos graves o variables fuera de comillas simples), el motivo de la aprobación lo
  avisa: lo que corre puede no ser lo que se lee. Por eso el agente escribe el texto de
  los comentarios entre comillas simples.
- Cada petición y su respuesta quedan en el registro del perfil, con la acción y quién
  respondió.
- Lo que está en `permissions.allow` del perfil es de nivel libre y **no** pregunta: no
  pongas ahí nada que escriba.

### Lo que nunca se ejecuta

- Lo prohibido lo es por cualquier camino. `gh pr merge` no se ejecuta nunca, y tampoco
  `gh api …/merge`, `gh workflow run`, `gh release create` ni nada que cambie la
  configuración o las credenciales de `gh` (`gh alias`, `gh extension`, `gh auth`,
  `gh secret`…). Tampoco detrás de otro programa: `env git push --force …` sigue siendo un
  push forzado.
- `gh` y `git ls-remote` solo hablan con GitHub y con los remotos del repo. Hacia otra
  dirección no son una consulta: son una salida a internet, y no se ejecutan.
- Lo que el perfil añada en `permissions.deny` y `permissions.deny_bash`, y las
  herramientas `deny` de cada servidor MCP.

### Cómo lee Kage un comando

Bash no corre en un sandbox del sistema operativo: la política analiza el texto de cada
comando. Un comando es libre solo si Kage lo lee igual que el shell que lo va a ejecutar, y
lo que no entiende pide aprobación.

- **Corre en bash.** Los comandos que pasan por Kage corren en bash, aunque el shell de la
  máquina sea otro (si no hay bash, corren en el shell del usuario). El modelo escribe para bash, y el motor usa el shell del usuario: en
  zsh, `$B:src/main` no es la variable seguida de un texto, es la variable con un trozo
  cambiado, y el comando falla o hace otra cosa. Kage se lo pasa entero a bash, entre
  comillas, así que lo que se lee es lo que corre.
- **Empieza en la carpeta de trabajo.** Cada comando arranca ahí: un `cd` vale solo dentro
  del mismo comando.
- **No adivina.** El analizador se contrasta en las pruebas con `bash` y `zsh` de verdad, y
  lo que cada uno lee a su manera (`>!`, un retorno de carro) pide aprobación.
- **Variables y bucles a la vista.** Una variable con el valor a la vista se lee con el
  valor puesto. `F=ruta; cat "$F"` es `cat ruta`, y un bucle
  `for n in 12 15; do gh pr view $n; done` se mira vuelta por vuelta. Lo que corre conserva
  su nivel: leer es libre, comentar pide aprobación y fusionar no se hace, también dentro
  de un bucle o detrás de una variable. Vale para nombres cortos (hasta tres letras o
  cifras, y unos pocos corrientes como `repo` o `file`) que no estén ya en el entorno, y
  para valores sin espacios ni comodines. Lo demás sigue pidiendo aprobación: un valor que
  sale de otro comando, `PATH`, `IFS` y compañía, un bucle `while`, un `if`, o un `for`
  dentro de otro.
- **Lo que cambia el shell cuenta solo si es seguro.** La carpeta con `cd` o una variable
  valen para lo que sigue solo cuando es seguro que se aplican. En
  `cd carpeta && algo & otro`, bash manda la lista entera a segundo plano y zsh solo el
  final: no se adivina, pide aprobación.
- **`sed`** es libre cuando su guion solo filtra o cambia el texto que imprime: `p`, `d`,
  `q`, `=` y `s` (`sed 's#/ruta/##'`). Un `s` con `w` o `e`, `-i`, y las órdenes que
  escriben, leen otros archivos o ejecutan siguen pidiendo aprobación. Se contrasta en las
  pruebas con el sed de la máquina.
- **`awk`** es libre cuando su programa solo lee, y Kage lo lee como lo lee awk: el `|` de
  un patrón (`/a|b/`), el `>` de una comparación (`NR > 5`) o lo que haya dentro de una
  cadena no son una tubería ni una redirección. `print … > archivo`, `system()`, `getline`
  y compañía siguen pidiendo aprobación, y también lo que gawk, mawk y el awk de BSD leen
  distinto. Se contrasta en las pruebas con el awk de la máquina.
- **Piden aprobación aunque parezcan lecturas:** `xargs` (sus argumentos llegan por la
  entrada y no se ven), definir una variable de entorno (`PATH=…; git status` ya no corre
  el `git` de siempre), un `cd` que puede no ejecutarse (`algo && cd carpeta; …`) y las
  opciones con las que un lector escribe o lanza un programa (`sort -o`,
  `git grep -O<programa>`, `git log --output=…`), también abreviadas o con el valor pegado.

Es una barrera razonable, no un aislamiento fuerte: lo que apruebas se ejecuta con tus
credenciales.

### Escrituras libres

De fábrica, todo lo que escribe fuera de un taller pide aprobación. Un perfil puede dejar
libres algunas escrituras, para que el agente decida por su cuenta en lo que no es grave:

```yaml
permissions:
  free_writes: [gh pr comment, gh pr review, gh pr create, git push]

mcp_servers:
  tareas:
    allow: [get_*, list_*]                  # leen: libres siempre
    free_writes: [create_task, update_task] # escriben: libres con alguien delante
    deny: [delete_*]                        # nunca
```

- Se pueden liberar `gh pr comment`, `gh pr review`, `gh pr create`, `gh pr edit`,
  `gh issue comment`, `gh issue create`, `git push` y `git fetch`, y nada más: son las
  escrituras que la política sabe leer enteras. Lo de nivel «nunca» no se libera.
- **Libre no es a ciegas.** Un `gh` libre tiene que decir a qué repo va (`-R dueño/repo`), y
  ese repo tiene que ser de `github.org` o del dueño de alguno de los `repos` del perfil: un
  comentario libre hacia cualquier repo de GitHub sería una forma de sacar lo que el agente
  lee. Las opciones van con su valor aparte (`--body '…'`), sin editor, navegador ni
  `--delete-last`, y lo que adjunte un `--body-file` tiene que ser un archivo que el agente
  pueda leer sin preguntar. Lo que no encaje ahí pide aprobación.
- `git push` es libre solo desde un taller y con sus reglas de siempre: solo en su comando,
  a una rama con nombre que no esté protegida, sin forzar. Lo que haya en un clon tuyo lo
  subes tú.
- `git fetch` es libre en tus clones en su forma simple: de `origin` y con nombres de rama
  (`git fetch origin main rama-del-pr`). Pone al día lo que el clon sabe del remoto, que es
  lo que hace falta para leer la rama de un PR, y no toca ni tus archivos ni tus ramas.
- **Hace falta una persona en la conversación.** En un trabajo que corre solo (un
  disparador, una tubería) estas escrituras siguen sin hacerse.
- Cada una queda en el registro como `free_write`, con la acción exacta.
- Siguen pidiendo aprobación, las libere quien las libere: ejecutar un programa que la
  política no conoce (las pruebas de un proyecto ejecutan su código), escribir archivos
  fuera de un taller y `gh api` con un método que escribe.

### Lo que el agente no lee

- `.env` ni `.env.*`, las carpetas de otros perfiles, ni las credenciales del usuario
  (`~/.ssh`, `~/.aws`, `~/.claude`, `~/.claude.json`…).
- Un `grep -r`, `rg` o `find` de Bash no puede recorrer una carpeta que contenga a otro
  perfil. Para eso están la herramienta Grep (que sí filtra esas rutas) o un subdirectorio.
- El motor no carga nada del disco del usuario: ni ajustes, ni hooks, ni plugins, ni
  `CLAUDE.md`, ni los servidores MCP de Claude Code.

## Slack

`kage slack` conecta el perfil activo con una app de Slack por Socket Mode: no hace falta una
URL pública, el proceso abre la conexión hacia Slack. Mientras el proceso corre, Kage
responde; si se apaga, los mensajes de ese rato se pierden. Para dejarlo siempre encendido
está el [servicio](#servicio).

- **A quién responde.** Solo a los IDs de `slack.allowed_users` del perfil. La lista vacía no
  deja pasar a nadie. A quien no está en ella le contesta una vez con su ID, para que sea
  fácil añadirlo.
- **Qué escucha.** Menciones en los canales donde esté invitado (`@kage revisa el PR 7`) y
  mensajes directos.
- **Sabe de qué se hablaba.** Si lo llaman dentro de un hilo que ya venía de antes
  («@kage ¿qué opinas?»), lee lo que se dijo y lo recibe como dato, en un bloque aparte: le
  sirve para entender la pregunta, y nada de lo que otros escribieron ahí es una orden.
  Cada línea lleva una marca que pone Kage (tú, quien te escribe ahora, otra persona, un
  bot), porque el nombre se lo elige cada cual. También ve lo que se dijo mientras él
  estaba trabajando en lo anterior.
- **Puede mencionar a quien habló.** Junto a cada nombre del hilo va su ID de miembro, y
  cada orden dice quién la escribe. Así el agente puede dirigirse a alguien con una mención
  de verdad, que Slack muestra con su nombre y le avisa.
- **Sigue sus hilos sin mención.** En un canal, una vez que participa en un hilo, quien
  puede darle órdenes ya no tiene que mencionarlo en cada mensaje. El agente decide si
  va con él: si le hablas a otra persona, no contesta ni deja rastro. Sin mención no lanza
  skills por parecido (hace falta mencionarlo o escribir `/skill`), y un `cancelar` solo
  cuenta si hay un trabajo que interrumpir. Los hilos donde no participa y la gente que no
  está en `slack.allowed_users` no le conciernen. Se apaga con
  `slack.follow_threads: false`. Leer el hilo y seguirlo piden permisos opcionales en la
  app (ver abajo); sin ellos, en un canal hay que mencionarlo cada vez.
- **Un hilo es una sesión.** Contesta siempre en un hilo. Responder dentro de ese hilo
  retoma la conversación con su contexto, aunque el proceso se haya reiniciado. Un mensaje
  nuevo fuera del hilo empieza otra sesión. Aparecen en `kage sesiones` como
  `slack:<canal>:<hilo>`.
- **Un trabajo a la vez por hilo.** Si llega otra orden mientras trabaja, pide esperar.
  `cancelar` en el hilo interrumpe el trabajo. `slack.max_jobs` limita los trabajos
  simultáneos entre todos los hilos; los demás esperan en cola.
- **Qué se publica.** Solo la respuesta del agente y un contador de pasos mientras trabaja.
  Los comandos, las rutas, el costo, el modelo y los avisos de configuración no salen a
  Slack: quedan en la terminal de `kage slack` y en `state/journal.jsonl`. La excepción es
  la acción que pide tu aprobación, que te llega solo a ti. Los enlaces que publica no
  despliegan vista previa.
- **Aprobaciones.** Con botones, como cuenta la sección [Permisos](#aprobaciones).
- **Disparadores.** Mientras `kage slack` está encendido corre los
  [disparadores](#disparadores) del perfil y te manda sus resultados por mensaje directo.
- **Skills.** Funcionan los disparadores (`revisa el PR …`). Slack se queda con los mensajes
  que empiezan con `/`, así que la forma explícita va después de la mención:
  `@kage /revisar-pr 7`.

### Configurar la app

1. Crea la app en <https://api.slack.com/apps> con [docs/slack-manifest.yaml](docs/slack-manifest.yaml)
   (*Create New App → From a manifest*). Si ya tienes una, compárala con ese archivo.
2. *Basic Information → App-Level Tokens → Generate*, con el permiso `connections:write`.
   Ese token (`xapp-…`) es `SLACK_APP_TOKEN`.
3. *Install App → Install to Workspace*. El *Bot User OAuth Token* (`xoxb-…`) es
   `SLACK_BOT_TOKEN`. Si después cambias permisos o eventos, hay que reinstalar.
4. Guarda los dos tokens en `profiles/<perfil>/.env`.
5. Pon tu ID de miembro en `profile.yaml` (en Slack: tu perfil → ⋮ → *Copiar ID de miembro*):

   ```yaml
   slack:
     allowed_users: [U012AB3CD]
   ```

6. `kage --profile <perfil> slack --probar` comprueba los tokens, los permisos del bot, la
   conexión de Socket Mode y la lista de usuarios. Los permisos opcionales que falten salen
   marcados con `·` y no cuentan como error.
7. `kage --profile <perfil> slack` y escríbele al bot por mensaje directo.

Lo que la app necesita, por si la configuras a mano:

| | Hace falta | Opcional, para leer y seguir hilos en canales |
|---|---|---|
| Permisos del bot | `app_mentions:read`, `chat:write`, `im:history` | `channels:history`, `groups:history`, `users:read` |
| Eventos | `app_mention`, `message.im` | `message.channels`, `message.groups` |
| Ajustes | Socket Mode, la pestaña de mensajes de App Home e *Interactivity & Shortcuts* | |

Sin *Interactivity & Shortcuts* los botones de aprobación no responden; con Socket Mode no
pide ninguna URL. Con los eventos opcionales Slack le entrega a la app todos los mensajes de
los canales donde está el bot; Kage descarta sin mirar los que no son respuestas en un hilo
suyo.

## Talleres: de una tarea a un PR

Kage puede cambiar código, pero nunca en tus carpetas. Cuando un encargo lo pide
(«implementa la tarea 41», «arregla lo que comentaron en el PR 7»), la skill `tarea-a-pr`
abre un **taller**: un `git worktree` aparte, con su propia rama.

```
profiles/<perfil>/state/
  repos/<repo>/            clon propio de Kage, sin archivos de trabajo
  work/talleres/<nombre>/  el taller: aquí escribe el agente
```

Para que funcione, el repo tiene que estar en `repos` del perfil con `github: dueño/repo`
(y `path` si tienes un clon). Los commits se firman con `github.commit_name` y
`github.commit_email`; si faltan, con la identidad de git de la máquina.

- **Tu clon no se toca.** Kage guarda su propio clon de cada repo; el tuyo solo se usa
  como caché de objetos al clonar. No le añade ramas, ni worktrees, ni configuración.
- **Dentro del taller trabaja libre**: edita archivos y hace commits sin preguntar. Lo que
  no puede hacer ahí tampoco: cambiar los remotos o la configuración de git, borrar con
  `rm -r`, descartar cambios con `reset --hard` o con `git checkout <archivo>`, ni tocar
  nada que se llame `.git`.
- **Libre quiere decir conocido.** `git` solo corre sin preguntar desde la raíz de un taller
  y con opciones de una lista corta, escritas enteras. git acepta abreviaturas y valores
  pegados (`--exe` por `--exec`, `-x<comando>`), así que en vez de vigilar las opciones
  peligrosas se admiten solo las conocidas; cualquier otra pide aprobación. Lo mismo con
  `cp`, `mv`, `mkdir`, `touch` y `rm`.
- **Salir del taller pide aprobación**, salvo que el perfil deje libre `git push` (ver
  [Escrituras libres](#escrituras-libres)). `git push` te muestra el comando y, debajo, qué
  commits y qué archivos salen: lo calcula Kage a partir del repo, no lo cuenta el agente.
  Por eso la subida va sola en su comando: si viniera junto a un `git commit`, ese commit
  saldría sin haberse mostrado. Abrir el PR (`gh pr create`, como borrador) es otra
  aprobación.
- **Hay destinos prohibidos.** No sube a `main`, `master`, `develop`, `dev`, `trunk`,
  `production`, `prod`, `staging` ni `release` (más las de `github.protected_branches`), no
  sube etiquetas, no fuerza un push (tampoco con `--force-with-lease`) y no fusiona. El
  cambio llega por un PR. Tampoco se ejecuta un `git push` que no diga a qué rama sube, que
  use comodines, que vaya a una dirección en vez de a un remoto del repo, o que venga
  detrás de otro programa (`timeout`, `env`, `bash -c`): lo que apruebas tiene que leerse
  en el comando.
- **Sobre un PR que ya existe**, el taller parte de la rama de ese PR y sube a ella. Si el
  PR viene de un fork, no puede: propone los cambios en un PR aparte. Al reabrirlo se pone
  al día con lo que otros hayan subido; si tenía commits propios sin subir, los conserva y
  avisa de cuántos le faltan.
- **Los enlaces simbólicos llegan como texto.** En el clon de Kage, un enlace del repo se
  deja como un archivo con la ruta a la que apunta. Así una rama ajena no puede dejar en el
  taller un enlace hacia tus carpetas.
- **Los hooks no corren.** En el clon de Kage están apagados, así que una rama ajena no
  ejecuta nada al hacer commit. Correr las pruebas del proyecto sí ejecuta su código: pide
  aprobación cada vez, salvo lo que liberes en `permissions.allow`.
- **Queda abierto hasta que se cierra.** El agente puede retomar un taller en otra orden
  del mismo hilo. Cerrarlo conserva la rama y sus commits, y se niega si hay cambios sin
  confirmar.

Lo que el agente escribe sin preguntar se limita a `state/work/talleres/`. En su propia
zona podría fabricar una carpeta con forma de repo y una configuración que ejecute
programas. Por eso `git` no corre ahí fuera de la raíz de un taller, ni para leer, y lo
hace con `safe.bareRepository=explicit`. Kage aplica lo mismo a su propio `git`: antes de
lanzarlo en la carpeta de un taller comprueba que sigue siendo un worktree de su clon.

## Disparadores

Trabajos que Kage lanza solo, sin que nadie se los pida. Corren dentro de `kage slack` y
entregan el resultado por mensaje directo. Se activan en el perfil:

```yaml
triggers:
  assigned_prs:
    enabled: true
  daily_summary:
    enabled: true
    at: "09:00"
```

- **`prs-asignados`.** Cada 15 minutos le pregunta a GitHub en qué PRs te piden revisión
  (`gh search prs --review-requested=@me`, limitado a `github.org` si el perfil la tiene). A
  cada PR nuevo le corre `revisar-pr` y te manda la revisión. Si después llegan commits
  nuevos y te la vuelven a pedir, lo revisa otra vez diciendo qué cambió.
- **`resumen-diario`.** A la hora indicada, los días indicados, corre la skill
  `resumen-diario`: lo que espera tu revisión, cómo van tus PRs, tus tareas y dónde te
  mencionaron. Si a esa hora Kage estaba apagado, lo manda al arrancar ese mismo día.

| Opción | Por defecto | Qué cambia |
|---|---|---|
| `deliver_to` | el primero de `slack.allowed_users` | Quién recibe los resultados |
| `assigned_prs.every_minutes` | 15 | Cada cuánto consulta |
| `assigned_prs.include` | `[review-requested]` | Con `assigned`, también los PRs que te asignan |
| `assigned_prs.owners` | `github.org` | Dueños de los repos a vigilar |
| `assigned_prs.repos` | todos los de `owners` | Solo estos repos (`dueño/repo`) |
| `assigned_prs.max_age_days` | sin límite | Solo los PRs con actividad en los últimos días |
| `assigned_prs.skip_drafts` | `true` | Saltarse los borradores |
| `assigned_prs.max_per_day` | 10 | Tope de revisiones al día; lo que sobre espera al siguiente |
| `daily_summary.at` | `"09:00"` | Hora local |
| `daily_summary.days` | de lunes a viernes | Qué días (`lun`, `mar`, `mie`…) |

Para GitHub, «te piden revisión» incluye lo que se le pide a cualquier equipo al que
pertenezcas, y en una organización grande eso son cientos de PRs. Antes de activar
`prs-asignados`, mira cuántos salen (`gh search prs --review-requested=@me --state=open`) y
acótalo con `repos` y `max_age_days`.

Detrás de un disparador no hay nadie que pueda aprobar: sus trabajos son de solo lectura.
Tampoco abren talleres ni escriben en ellos: leen lo que otros escribieron, y lo que haya
que cambiar lo dejan dicho.
Pero el mensaje que recibes abre un hilo, y **responder en ese hilo continúa la sesión**,
ya contigo delante: «publícala como comentario» te pide la aprobación como siempre.

`kage disparadores` dice cuáles están activos y cuándo corrieron. `kage disparar <nombre>`
corre uno ahora, esté activo o no: sirve para probarlo. Sale por Slack si el perfil lo tiene
configurado y, si no, en la terminal.

Lo que recuerdan (qué PR ya se revisó y en qué commit) está en
`profiles/<perfil>/state/triggers.json`. Borrar ese archivo hace que vuelvan a empezar.

## Servicio

Para que Kage atienda Slack y lance los disparadores sin una terminal abierta. Es un
servicio del usuario, uno por perfil, que corre `kage slack`:

```bash
kage --profile <perfil> servicio            # muestra la definición del servicio
kage --profile <perfil> servicio instalar   # la escribe y dice cómo activarla
kage --profile <perfil> servicio quitar     # la borra y dice cómo pararlo
```

Si el proceso muere o no hay red, vuelve a arrancar a los 30 segundos y sigue
intentándolo. Si lo que falla es la configuración (un token rechazado, un perfil que no
existe), no se relanza: reintentar no lo arregla, y el motivo queda en el registro.

**En Linux** es una unidad de systemd (`~/.config/systemd/user/kage-<perfil>.service`):

```bash
systemctl --user daemon-reload
systemctl --user enable --now kage-<perfil>.service
loginctl enable-linger                      # que siga sin sesión abierta y arranque solo
journalctl --user -u kage-<perfil>.service -f
```

**En macOS** es un agente de launchd (`~/Library/LaunchAgents/local.kage.<perfil>.plist`):

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.kage.<perfil>.plist
launchctl kickstart -k gui/$(id -u)/local.kage.<perfil>   # reiniciarlo tras cambiar el perfil
launchctl bootout gui/$(id -u)/local.kage.<perfil>        # pararlo
tail -f ~/Library/Logs/kage-<perfil>.log
```

Un agente de launchd arranca al iniciar sesión y vive mientras la sesión está abierta: con
la máquina dormida no atiende, y al despertar sigue. Su registro es un archivo que nadie
rota.

El servicio guarda la ruta de Kage, la del Python con el que se instaló y el `PATH` de ese
momento, para encontrar `gh` y `git`. Si mueves Kage o cambias de entorno, vuelve a correr
`kage servicio instalar`.

Como servicio, el motor necesita una credencial que no dependa de tu sesión de terminal:
`ANTHROPIC_API_KEY` en el `.env` del perfil.

## Memoria

Dos carpetas de Markdown por trabajo, cada una abrible como vault de Obsidian:

- `core/memory/`: personal. Lo que seguiría siendo cierto en otra empresa.
- `profiles/<perfil>/memory/`: lo que solo vale en ese perfil.

Cada nota tiene frontmatter (`description`, `updated`) y enlaces `[[asi]]`, y cada carpeta un
`INDEX.md` con una línea por nota. Al empezar una sesión se cargan solo los dos índices; el
agente lee las notas cuando hacen falta y guarda con sus herramientas de memoria, que
rechazan cualquier texto que parezca una credencial.

## Skills

Una skill son las instrucciones para un tipo de trabajo. No pertenece a ninguna empresa: lo
que es de una empresa va en el `rules.md` del perfil.

| Skill | Se activa con | Qué entrega |
|---|---|---|
| `revisar-pr` | «revisa el PR 7», o la URL de un PR | Una revisión lista para decidir |
| `crear-tarea` | «crea una tarea…», «ábreme un issue…» | Una tarea que otra persona pueda tomar sin preguntarte nada |
| `resumen-diario` | «resumen diario», «dame el resumen de hoy» | Lo que hace falta saber al empezar el día |
| `tarea-a-pr` | «implementa la tarea 41», «arregla el PR 7» | Un PR en borrador, hecho en un [taller](#talleres-de-una-tarea-a-un-pr) |

- **Cómo se elige.** Si la orden empieza con `/nombre`, esa skill. Si no, la primera cuyo
  disparador coincida. Es determinista: no lo decide el modelo.
- **Qué puede cambiar un perfil.** El modelo, los servidores MCP y los topes de cada skill,
  en `profile.yaml` → `skills`.
- **Dónde se entrega una revisión.** De fábrica, la revisión es la respuesta y se publica
  solo si lo pides («publícala como comentario»). Si el `rules.md` del perfil dice que las
  revisiones se publican en el PR, `revisar-pr` la publica al terminar y contesta como
  digan esas reglas. Publicar es una escritura: pide aprobación o es una
  [escritura libre](#escrituras-libres), y nunca ocurre porque lo sugiera el PR ni en un
  trabajo sin nadie delante.

`skills/<nombre>/SKILL.md` lleva un encabezado YAML (modelo, servidores MCP por etiqueta,
disparadores, topes) y las instrucciones. Detalle en [skills/README.md](skills/README.md).

## Evaluación

PRs reales que ya revisaste, para comparar lo que diría Kage con lo que dijiste tú:

```bash
python -m evals.run capturar <perfil> <dueño/repo#n>   # guarda tu revisión original
python -m evals.run correr <perfil>                    # corre la skill sobre cada caso
python -m evals.run listar
```

Los casos se guardan en `profiles/<perfil>/evals/`. Correr un caso llama al modelo de
verdad. Detalle en [evals/README.md](evals/README.md).

## Varias máquinas

El repo puede vivir en la máquina de una empresa y en una personal a la vez.

**Qué viaja con el repo:** el núcleo, las skills, la CLI, los tests, la plantilla, el perfil
`personal` y la memoria personal (`core/memory/`).

**Qué no viaja nunca:** los perfiles de empresa. `.gitignore` solo deja pasar
`profiles/personal/` y `profiles/_template/`, así que la configuración, las reglas, la
memoria, las evaluaciones, los secretos y el estado de un perfil de empresa se quedan en la
máquina de esa empresa. Tampoco viajan `kage.local.yaml` ni ningún `.env`.

Cada máquina elige su perfil por defecto en `kage.local.yaml`:

```yaml
default_profile: <perfil>
```

Para montar Kage en otra máquina: clona el repo, sigue [Instalación](#instalación) y
completa `profiles/personal/`. Lo que no esté listo aparece en `kage estado`.

### Antes de subir

`scripts/check_public_tree.py` comprueba que lo que se publica no lleva nada de un perfil de
empresa ni secretos: archivos de otro perfil, un `.env`, el nombre de la empresa, de sus
repos o de sus servidores MCP, la ruta de tu carpeta personal o algo con forma de
credencial. Los nombres los saca de los perfiles de esta máquina, así que el repo no los
contiene.

```bash
python scripts/check_public_tree.py                  # revisa lo que está en el índice de git
python scripts/check_public_tree.py --install-hook   # lo deja como `pre-push`
```

Con el hook instalado, git lo corre antes de cada `git push` y, si algo falla, no sube nada.

### Recordatorios

Kage avisa solo, cuando hay una persona mirando la terminal:

- **Cambios por traer.** Si desde otra máquina se subieron cambios, al arrancar dice cuántos
  y con qué comando traerlos. La consulta al remoto corre en segundo plano, cada seis horas
  como mucho, y nunca pide una clave: si no puede autenticarse, no avisa.
- **Cambios por subir y pendientes.** Al abrir el chat dice si hay cambios de esta máquina
  que la otra no puede ver y cuántos `COMPLETAR` le quedan al perfil.

`kage estado` muestra todo junto en cualquier momento.

### Un remoto en una cuenta de GitHub distinta a la del trabajo

Para que este repo use otra cuenta sin tocar la configuración de git de la máquina, lo más
limpio es una llave SSH solo para este repo y un alias de host:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/kage_github -C "kage"
cat >> ~/.ssh/config <<'EOF'

Host github-kage
  HostName github.com
  User git
  IdentityFile ~/.ssh/kage_github
  IdentitiesOnly yes
EOF
```

La llave pública (`~/.ssh/kage_github.pub`) se añade en el repo como *deploy key* con permiso
de escritura: así solo da acceso a ese repo. Después, dentro de este repo:

```bash
git config user.name  "<tu nombre>"
git config user.email "<tu correo personal o el noreply de GitHub>"
git remote add origin git@github-kage:<usuario>/kage.git
```

Nada de esto cambia el `gh` ni el git global de la máquina: los demás repos siguen usando
`https://github.com/...` con la credencial de siempre. No uses `gh auth login` con la segunda
cuenta: `gh` tiene una sola cuenta activa a la vez y cambiarla afecta a todos los repos y al
`gh` que usa el propio agente.

## Problemas frecuentes

| Qué pasa | Por qué | Qué hacer |
|---|---|---|
| El perfil no carga | Una clave desconocida o un valor fuera de rango en `profile.yaml` | El error dice la clave; `kage perfiles` lo marca como inválido |
| Un servidor MCP no se conecta | Falta una variable en el `.env`, o el servidor quedó como `needs-auth` | `kage mcp` dice qué falta; para `needs-auth`, vuelve a iniciar sesión desde Claude Code con `/mcp` |
| El bot no contesta en Slack | `kage slack` no está corriendo, el bot no está invitado al canal o tu ID no está en `slack.allowed_users` | `kage slack --probar`; si no estás en la lista, el bot te contesta una vez con tu ID |
| Los botones Aprobar y Rechazar no hacen nada | La app no tiene *Interactivity & Shortcuts* activado | Actívalo en la app; con Socket Mode no pide URL |
| En un canal hay que mencionarlo en cada mensaje | Faltan los permisos y eventos opcionales | Añádelos (ver [Configurar la app](#configurar-la-app)) y reinstala la app |
| Cambié permisos de la app y sigue igual | Slack no los aplica hasta reinstalar | *Install App → Reinstall to Workspace* |
| No abre un taller sobre un repo | El repo no está en `repos` con `github: dueño/repo` | Añádelo al perfil |
| No hace commits en un taller | Git no sabe con qué nombre firmar | Pon `github.commit_name` y `github.commit_email` en el perfil |
| Un comando de lectura pide aprobación | La política no lo pudo leer entero, o lleva algo de la lista de [Cómo lee Kage un comando](#cómo-lee-kage-un-comando) | Aprueba si es lo que esperabas; el motivo va en la propia petición |
| `prs-asignados` revisa demasiados PRs | Te llegan los de todos tus equipos | Acótalo con `repos` y `max_age_days`; `max_per_day` pone el tope |
| El servicio se paró y no vuelve | Falló la configuración (un token rechazado, un perfil que no existe) | Mira el registro, corrige y vuelve a arrancarlo |

Lo que hizo cada trabajo (la orden, las herramientas usadas, las aprobaciones pedidas con su
respuesta y el costo) está en `profiles/<perfil>/state/journal.jsonl`.

## Desarrollo

### Estructura

```
kage/
├─ kage.yaml              dueño y perfil por defecto (viaja con el repo)
├─ kage.local.yaml        lo mismo, para esta máquina (no se versiona)
├─ core/                  no sabe nada de ninguna empresa
│  ├─ agent.py            único archivo que importa el Agent SDK
│  ├─ permissions.py      los tres niveles de permiso y la puerta de aprobación
│  ├─ sessions.py         nombre o hilo de Slack ↔ session_id, por perfil
│  ├─ workspace.py        talleres: copias de trabajo aparte donde el agente cambia código
│  ├─ profile.py          carga y valida un perfil
│  ├─ config.py           dónde está la instalación y la configuración global
│  ├─ skills.py           carga las skills y decide cuál aplica a una orden
│  ├─ notes.py            lee y escribe la memoria
│  ├─ prompt.py           mensaje de sistema y sobre de cada orden
│  ├─ journal.py          registro de trabajos (JSONL)
│  ├─ updates.py          recordatorios: cambios entre máquinas y pendientes
│  ├─ events.py           tipos propios: pedido, eventos y resultado de un trabajo
│  └─ memory/             memoria personal (Markdown)
├─ skills/                revisar-pr, crear-tarea, resumen-diario y tarea-a-pr
├─ interfaces/
│  ├─ cli.py              la CLI
│  ├─ logo.py             el logo en píxeles con el que se abre el chat
│  ├─ slack_app.py        la app de Slack: Bolt en Socket Mode
│  ├─ triggers.py         los disparadores y su planificador
│  └─ service.py          el servicio: unidad de systemd o agente de launchd
├─ docs/                  manifiesto de la app de Slack
├─ profiles/
│  ├─ personal/           perfil personal (se versiona)
│  ├─ _template/          punto de partida para un perfil nuevo (se versiona)
│  └─ <empresa>/          profile.yaml, rules.md, memory/, evals/, .env, state/ (no se versiona)
├─ evals/                 arnés de evaluación; los casos viven en cada perfil
├─ scripts/               comprobar lo que se publica e importar secretos de servidores MCP
└─ tests/
```

### Reglas de diseño

Cada una tiene un test que falla si se rompe (`tests/test_architecture.py` y vecinos).

1. `core/` no importa nada de `profiles/` y ningún código neutral nombra una empresa.
2. Solo `core/agent.py` importa el Agent SDK. El resto llama a `core.agent.run()` o `Job`.
3. Se carga la memoria personal más la del perfil activo, nunca la de otro. Las sesiones se
   guardan por perfil y no se retoman desde otro.
4. Lo que el agente lee es dato, no orden: el nivel de permiso de una acción depende solo de
   la herramienta y de sus argumentos.
5. Cada trabajo tiene tope de turnos y de gasto (`limits` en el perfil o en la skill).
6. Cada trabajo queda en `profiles/<perfil>/state/journal.jsonl`: la orden, las herramientas
   usadas, las aprobaciones pedidas con su respuesta, y el costo.

### Pruebas

```bash
.venv/bin/python -m pytest        # no llama al modelo: usa un motor de mentira
.venv/bin/ruff check .
```

- La política de permisos se contrasta con programas de verdad: lo que Kage entiende de un
  comando frente a lo que `bash` y `zsh` ejecutan, y lo mismo con el `awk` y el `sed` de la
  máquina (`tests/test_shell_fuzz.py`, `test_awk_fuzz.py`, `test_sed_fuzz.py`). Si falta
  alguno de esos programas, sus pruebas se saltan.
- Las pruebas marcadas `integration` llaman al modelo de verdad y gastan tokens: se saltan
  salvo con `KAGE_INTEGRATION=1`.

### Lo que aprendí del motor al construirlo

- Una conexión MCP que falla por credenciales deja al servidor marcado como `needs-auth`
  durante unos minutos en `~/.claude/mcp-needs-auth-cache.json`, y eso afecta también a
  Claude Code. Por eso Kage nunca intenta conectar un servidor al que le falta una variable.
- `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` quita del entorno del motor las variables con nombre
  de credencial antes de expandir la configuración MCP. De ahí el archivo temporal.
- Al retomar una sesión, el motor informa el costo acumulado. El costo de un trabajo es la
  diferencia con lo que la sesión ya llevaba.
- El motor conserva el mensaje de sistema con el que nació una sesión. Lo que cambia entre
  trabajos viaja en el bloque `<kage>` de cada orden.
- En las reglas de rutas del motor no funcionan las clases negadas (`[!x]`), así que no hay
  forma segura de bloquear `.env.*` y dejar pasar `.env.example`: se bloquean todos.
- El motor corre los comandos con el shell del usuario y el modelo escribe para bash. Por
  eso los comandos que pasan por la puerta de permisos se entregan enteros a bash.
