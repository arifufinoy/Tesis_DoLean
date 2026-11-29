# Evaluación de DoLean con el dataset vocadito

## Dataset

**vocadito** (Bittner, Pasalo, Bosch, Meseguer-Brocal y Rubinstein, 2021; Spotify e IRCAM;
licencia CC BY 4.0; Zenodo 10.5281/zenodo.5578807): 40 fragmentos de canto solista monofónico
(13,6 min en total), en 7 idiomas, interpretados por cantantes con distintos niveles de formación
y grabados con dispositivos variados. Incluye anotaciones manuales de músicos:

* **f0** cuadro a cuadro (cada 5,8 ms),
* **notas** de dos anotadores independientes (A1 y A2): inicio, duración y tono.

El audio es WAV mono de 44,1 kHz y 16 bits, el mismo formato que DoLean usa internamente tras la
normalización, así que se evalúa exactamente el pipeline de producción (YIN + segmentación +
refinado a 44,1 kHz + PSOLA).

Reproducir: `python scripts/evaluate_vocadito.py --data datasets/vocadito --out docs/evaluacion`
(con `vocadito.zip` descomprimido en `datasets/vocadito`). Resultados por pista en
`vocadito_resultados.csv`; resumen en `vocadito_resumen.csv`. Los valores son **media ± desviación
típica sobre las 40 pistas**, como en el artículo del dataset.

## 1. Estimación de f0 (cuadro a cuadro)

Métricas de mir_eval con tolerancia de ±50 cents, comparadas con la línea base del artículo
(CREPE, red neuronal convolucional).

| Métrica | DoLean (YIN) | CREPE (artículo) |
|---|---|---|
| Voicing Recall | **0,976 ± 0,012** | 0,89 ± 0,03 |
| Voicing False Alarm | **0,283 ± 0,128** | 0,31 ± 0,08 |
| Raw Pitch Accuracy | 0,916 ± 0,050 | **0,98 ± 0,02** |
| Raw Chroma Accuracy | 0,930 ± 0,031 | **0,98 ± 0,01** |
| Overall Accuracy | **0,851 ± 0,059** | 0,82 ± 0,04 |
| Error mediano (cuadros correctos) | 5,8 ± 2,0 cents | — |

DoLean detecta mejor qué cuadros son cantados (Voicing Recall y Overall Accuracy más altos), y
CREPE es más preciso en el tono de cada cuadro (Raw Pitch Accuracy). Cuando el tono es correcto,
el error típico de DoLean es de unos 6 cents, por debajo del umbral de percepción (~10 cents).
La pista más difícil es vocadito_34 (RPA 0,68); las demás superan 0,82.

## 2. Segmentación en notas

F1 con tolerancia de 50 ms en el inicio y 50 cents en el tono, sin tener en cuenta el final
(criterio "Fno" del artículo). La línea base es Vocano, un transcriptor neuronal de notas.

| Comparación | F1 (sin final) |
|---|---|
| DoLean vs. A1 | 0,587 ± 0,120 |
| DoLean vs. A2 | 0,553 ± 0,135 |
| DoLean vs. mejor anotador por pista (Amax) | 0,601 ± 0,123 |
| Vocano vs. A1 / A2 / Amax (artículo) | 0,57 / 0,63 / 0,64 |
| **Acuerdo entre anotadores** A1 vs. A2 (techo) | 0,761 ± 0,092 (artículo: 0,74) |

DoLean, sin aprendizaje automático, segmenta al nivel de un transcriptor neuronal (0,60 frente a
0,64 en Amax). El acuerdo entre anotadores que mide el script (0,76) coincide con el que publica
el artículo (0,74), lo que valida la implementación de la métrica. Precisión 0,62 y exhaustividad
0,56 frente a A1: DoLean es algo conservador (prefiere no inventar notas).

## 3. Desviación en cents de cada nota (base de la puntuación)

Para cada nota de A1 se toma la mediana de la f0 de referencia en su parte central y su desviación
respecto al semitono más cercano; se compara con la desviación que calcula DoLean para la nota que
más se solapa con ella.

| Métrica | Valor |
|---|---|
| Error absoluto medio de la desviación | 11,2 ± 3,9 cents |
| Error mediano | 6,9 ± 3,5 cents |

## 4. Puntuación de afinación (0–100)

Puntuación de cada pista calculada con las notas y f0 de referencia frente a la que calcula DoLean.

| Métrica | Valor |
|---|---|
| Puntuación media (referencia / DoLean) | 62,1 ± 9,1 / 62,5 ± 8,8 |
| Error absoluto medio por pista | **3,0 ± 2,7 puntos** |
| Correlación de Pearson | **0,90** |

La puntuación de DoLean reproduce la de las anotaciones manuales: en promedio difiere 3 puntos
sobre 100 y ordena a los cantantes casi igual (r = 0,90).

## 5. Corrección de afinación (PSOLA)

Se corrige automáticamente cada nota detectada hacia el semitono más cercano (intensidad 1,
transición de 60 ms) y se mide la desviación media absoluta de las notas de A1 antes y después.

| Medición | Antes | Después |
|---|---|---|
| f0 de referencia desplazada con la curva de corrección | 24,5 ± 3,2 cents | **13,9 ± 3,8 cents** |
| f0 medida (YIN) sobre el audio corregido | 24,2 ± 3,3 cents | **15,2 ± 3,7 cents** |
| Con la escala detectada en lugar de cromática (referencia) | 24,5 cents | 13,9 cents |
| Puntuación de DoLean re-analizando el audio corregido | 62,5 | **89,9 ± 6,0** |

La corrección reduce la desafinación un **43 %** (24,5 → 13,9 cents) y lleva la puntuación de
62,5 a 89,9. El resto se debe sobre todo a que el desplazamiento es constante por nota y se basa
en la desviación estimada (error de ~11 cents, sección 3), y a la variación interna de cada nota
en el canto real (desviación típica de 19 cents dentro de una nota). Corregir a la escala
detectada da el mismo resultado que la corrección cromática en este dataset.

**Variante descartada.** Se probó un desplazamiento variable que sigue la deriva lenta del tono
dentro de la nota (media móvil de 150 a 500 ms). En vocadito empeoró el resultado (14,2 a
19,1 cents después de corregir, frente a 13,9) porque arrastra las entradas y glissandos de las
notas cortas, así que DoLean mantiene el desplazamiento constante por nota, que además conserva
intactos el vibrato y la expresión (vibrato medido: 19,8 cents tras corregir frente a 19,5 en el
original).

## 6. Tiempo de proceso

CPU de un núcleo (entorno de desarrollo), por segundo de audio:

| Operación | Tiempo | Para 3 min de audio |
|---|---|---|
| Análisis completo (YIN + segmentación + refinado) | 3,7 ms | 0,7 s |
| Corrección PSOLA de todas las notas | 3,2 ms | 0,6 s |

En el servidor gratuito de Render (≈10 veces más lento) esto equivale a unos 2–7 s para 3 minutos,
que se ocultan en parte con el análisis anticipado tras la carga.

## Limitaciones

* La tasa de falsos positivos de sonoridad (28 %) incluye respiraciones y ruido que YIN marca como
  voz; afecta poco a la puntuación porque esos fragmentos rara vez forman notas.
* vocadito no anota la tonalidad, así que la detección de tonalidad no se evalúa aquí.
* 40 pistas son una muestra pequeña: las conclusiones son indicativas, no definitivas.

## Referencia

R. M. Bittner, K. Pasalo, J. J. Bosch, G. Meseguer-Brocal y D. Rubinstein, "vocadito: A dataset of
solo vocals with f0, note, and lyric annotations", arXiv:2110.05580, 2021.
