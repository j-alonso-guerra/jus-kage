# Skills

Una skill son las instrucciones para un tipo de trabajo. Vive en `skills/<nombre>/SKILL.md`
y no pertenece a ninguna empresa: lo que es de una empresa (estándar de PRs, convenciones)
va en el `rules.md` del perfil.

## Formato

```markdown
---
name: revisar-pr                 # igual que la carpeta
description: Una línea.
model: claude-opus-5-5           # opcional; si falta, el del perfil
effort: high                     # opcional: low | medium | high | xhigh | max
mcp: [servicios, tareas]         # servidores MCP por etiqueta o por nombre
max_turns: 60                    # opcional; si falta, el del perfil
max_budget_usd: 5.0              # opcional
triggers:                        # expresiones regulares, sin mayúsculas ni acentos
  - '\b(revis\w*|review\w*)\b.*\b(prs?|pull requests?)\b'
---

Instrucciones en Markdown.
```

## Cómo se elige una skill

1. Si la orden empieza con `/nombre`, esa skill.
2. Si no, la primera cuyo disparador coincida con la orden.
3. Si ninguna coincide, no hay skill: el agente trabaja con el mensaje de sistema.

Es determinista: no decide el modelo. Las instrucciones viajan dentro de la orden, así que
una skill se puede usar en cualquier punto de una sesión.

## Servidores MCP

`mcp` pide servidores por etiqueta para no nombrar los de una empresa. Cada perfil decide qué
servidor tiene cada etiqueta (`tags` en `profile.yaml`). Con una skill activa se conectan
solo sus servidores; sin skill, los que el perfil marca `default: true`.

Un perfil puede cambiar el modelo, los servidores o los topes de una skill:

```yaml
skills:
  revisar-pr:
    model: claude-sonnet-5-5
    mcp: [tareas]
```

## Skills previstas

`revisar-pr`, `crear-tarea`, `resumen-diario` (que también lanza el disparador del mismo
nombre) y `tarea-a-pr`, que cambia código en un taller y lo sube como PR.
