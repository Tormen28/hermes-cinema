# Mejora de Cine (Plan A) · 2026-11-22

Documento de mejora sobre el motor Cine (`cinematic-film`) del plugin `hermes-cinema`.
Nace de un render real medido, no de una lista de deseos.

## Lo que se midió (render `fuego-real`)

| Dato | Valor |
|---|---|
| Salida | `out/film-final.mp4` · 25,17 s · 1920x1080 @ 30 · 65.599.618 B |
| Tiempo de render | **1.037,4 s (17,3 min)** → ~41 s de cómputo por segundo de película |
| Tomas de voz | 3 (`T01_open`, `T02_journey`, `T03_close`), voz local de Windows |
| Planos | **1** (25,17 s en un solo plano) |
| Audio | mezcla a **−15,0 LUFS**, silencio total 4,75 s (hueco máx. 2,94 s) |
| Negro | 0,53 s total (fundido), hueco máx. 0,33 s |
| Subtítulos | **ninguno** — el verificador los marca `skipped` |
| Veredicto | APROBADO con el spec de Cine (7 checks evaluados) |

## Los cuatro huecos, en orden de impacto

### M1 · Subtítulos dentro del pipeline (hueco real, no cosmético)

`core/cinematic/scripts/captions.py` y `burn_captions.py` existen, pero **no están en
`ETAPAS`** de `core/service/cinematic.py`:116. Por eso el verificador nunca comprueba
`captions` y el MP4 sale sin texto.

- Añadir etapa `caption` después de `narracion` y antes de `render`, generando `.ass`
  desde `script.json` (mismo `timing.json` que ya usa la narración).
- Opción de quemado (`burn_captions.py`) y de pista aparte, decidida por el proyecto.
- Consecuencia: `captions` deja de ser `skipped` y pasa a medirse (cobertura, velocidad
  de lectura, tamaño mínimo 28 px).

### M2 · Más de un plano por película

`render.py` produce un plano continuo. Un filme de 25 s en un plano único es correcto
para un teaser y pobre para cualquier otra cosa.

- Permitir `script.json` con N planos y duración por plano, usando las transiciones que
  el editor ya implementa (`xfade`, `worker.py:712`).
- Regla del verificador: `shots.max_count` 1-12 y `max_s` 30 ya están en el spec de Cine.

### M3 · El veredicto se firma solo

Hoy hay que pedir la verificación a mano después del render.

- Al cerrar un run `succeeded`, el motor Cine llama al verificador con su propio spec y
  sella `verdict` + `report` en el manifest.
- El estado del proyecto pasa a verificado sin intervención.
- Riesgo bajo: el verificador está aislado y probado.

### M4 · Coste por minuto

17,3 min para 25 s es aceptable para un render final y caro para iterar.

- Medir qué etapa pesa (voz, preparación de assets o render de frames) con los tiempos
  que ya se escriben en `status.json`.
- Cachear frames por hash de escena: si solo cambia audio o texto, no se re-renderiza.
- Objetivo: iterar audio/subtítulos en menos de 2 min.

### M5 · Plantillas de proyecto (pendiente desde 2026-11-08)

`docs/FUNCIONES-FALTANTES.md` ya lo listaba: crear un proyecto Cine desde una plantilla
(3 planos, música, subtítulos, logo) en vez de desde cero.

## Lo que NO entra en esta mejora

- Cambiar el motor de render de Cine: se queda como motor narrativo con voz local.
- Todo lo de motion graphics: eso vive en otro plugin, no aquí.
- Publicar en el catálogo de Nous: eso va con el release y su PR aparte.

## Orden propuesto

1. M1 (subtítulos) — cierra el único check que hoy no se mide.
2. M3 (veredicto automático) — convierte cada render en una señal de calidad.
3. M2 (varios planos).
4. M4 (coste) y M5 (plantillas).

## Cómo se comprueba

- M1: el verificador deja de devolver `skipped` en `captions` y mide cobertura y tamaño.
- M3: el manifest trae `verdict` no nulo sin pedir verificación.
- M2: un filme de 3 planos devuelve `shots: 3 shots` y pasa `max_count`/`max_s`.
- M4: segunda iteración de audio sobre el mismo proyecto por debajo de 2 min.
