# Evaluaciones

PRs reales que ya revisaste, para comparar lo que diría Kage con lo que dijiste tú.

```bash
python -m evals.run capturar <perfil> <dueño/repo#n>   # guarda el PR y tu revisión
python -m evals.run correr [<perfil>] [<caso> …]       # corre la skill sobre cada caso
python -m evals.run listar
```

Cada caso queda dentro de su perfil, en `profiles/<perfil>/evals/<repo>-<n>/`, para que los
PRs de una empresa no salgan de la carpeta de esa empresa:

- `caso.yaml`: perfil, repo, número y título.
- `revision-original.md`: tus reviews y comentarios, tal como están en GitHub.
- `resultado-<fecha>.md`: una corrida de `revisar-pr`, con modelo, turnos, costo y una
  huella de la skill y del `rules.md` con los que se hizo.

## Qué mirar al comparar

- ¿Encontró lo que tú marcaste como importante?
- ¿Marcó algo como bloqueante que tú dejaste pasar, o al revés?
- ¿Lo que afirma está comprobado en el código (`ruta:línea`)?
- ¿Cuánto costó y cuántos turnos usó?

## Detalles

- Solo sirve un PR de otra persona que tú revisaste. `capturar` rechaza los tuyos.
- La corrida le pide al agente que no lea las reviews ni los comentarios del PR. Si igual los
  lee, el resultado sale marcado como **contaminado**.
- Correr un caso llama al modelo de verdad: cuesta lo que cuesta una revisión.
- Vuelve a correr los casos cada vez que cambies una skill o un `rules.md`. La huella del
  encabezado dice con qué versión se hizo cada resultado.
- Los resultados no se versionan. Los casos se versionan solo en el perfil personal: los
  perfiles de empresa quedan fuera del repo.
