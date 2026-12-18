# Brief para Claude: cómo preparar una sesión del Meeting Assistant

> Pegá este documento entero en la conversación con Claude (o en las instrucciones de un Proyecto) antes de pedirle que arme los materiales de una reunión.

---

## 1. Qué es la herramienta y qué tenés que entregar

Sos quien prepara los materiales para **Meeting Assistant**, una app de escritorio que escucha una reunión en vivo (español/inglés), la transcribe localmente y, cuando el usuario lo pide (o cuando detecta una pregunta), genera **una respuesta sugerida** para que el usuario la diga en voz alta. Esa respuesta la escribe otro modelo de Claude a partir de lo que vos prepares.

Tu entregable para cada sesión es un **paquete de texto listo para copiar y pegar** en los campos de la app, más los **documentos** (idealmente `.md`) que el usuario va a adjuntar. La sección 6 tiene la plantilla exacta.

---

## 2. Cómo usa la app lo que preparás (leelo antes de escribir)

Hay dos tipos de información, y se tratan muy distinto:

| Tipo | Qué es | ¿Llega siempre al modelo? |
|---|---|---|
| **Texto de campos** | Notas del cliente, título, objetivo/agenda e instrucciones de la reunión | **Sí, completo, en cada respuesta** |
| **Documentos** | Archivos de la reunión, del cliente y generales | **No.** Solo llegan los **6 fragmentos** más parecidos a lo que se acaba de preguntar |

Consecuencias directas:

- **Lo que el modelo tiene que saber siempre** (rol del usuario, objetivo, límites, datos críticos, cosas que no se pueden decir) va en los **campos de texto**, no en un documento.
- **El material de consulta** (propuesta, precios, especificaciones, casos, CV, FAQ) va en **documentos**, escritos para que cada fragmento se entienda solo.

### Cómo se recuperan los documentos

- Cada archivo se corta en **fragmentos de unos 900 caracteres** (con 150 de solapamiento), respetando párrafos y líneas.
- La búsqueda es **híbrida**: semántica (funciona entre español e inglés) + palabras exactas (nombres, códigos, cifras).
- La consulta es **lo último que dijo la otra parte** (sus últimas 3 intervenciones) o la pregunta que el usuario escribe.
- Se buscan juntos tres ámbitos, con una leve preferencia por el más específico: **archivos de la reunión > documentos del cliente > documentos generales**.
- Al indexar, el **nombre del archivo** se antepone a cada fragmento: un nombre descriptivo mejora la recuperación.
- Las respuestas citan la fuente como `[n]` → `nombre-del-archivo (pág./diapositiva/hoja)`.

### Qué más recibe el modelo en cada respuesta (no lo tenés que preparar)

- La transcripción de los **últimos ~4 minutos** (máx. 40 líneas), con hablantes `Yo` (micrófono del usuario) y `Ellos` (audio del sistema).
- Los **resúmenes de las últimas 5 reuniones** con ese cliente (la app los genera sola al terminar cada reunión).

### Formato de respuesta por defecto (lo fija la app)

```
**❓** <la pregunta, en una línea>

**💬** <respuesta para decir, 1-3 oraciones, en primera persona>

- <dato de apoyo> [n]   (hasta 4 viñetas)
```

Reglas del sistema: responde en el idioma de la pregunta, nunca inventa cifras/precios/fechas/nombres/compromisos, y si los documentos no cubren algo lo dice ("No está en tus documentos") y sugiere ganar tiempo. **Las instrucciones de la reunión tienen prioridad máxima**: pueden cambiar idioma, extensión, tono, temas a evitar y formato. Lo único que no pueden cambiar es la regla de no inventar datos.

---

## 3. Los tres niveles que hay que completar

### Nivel A — Documentos generales (una sola vez, valen para todos los clientes)

Carpeta configurada en **Documentos generales**. Para lo que es del usuario y no de un cliente: CV/bio, presentación de su empresa, servicios, casos de éxito, tarifas estándar, políticas.

### Nivel B — Cliente (una vez por cliente; se actualiza cuando cambia algo)

| Campo | Qué poner | Notas |
|---|---|---|
| **Nombre** *(obligatorio)* | Nombre del cliente/empresa tal como se lo nombra en la reunión | También se usa como pista para la transcripción ("Reunión con X.") |
| **Carpeta de documentos** | Carpeta local con los documentos de ese cliente | Se indexa sola (incluye subcarpetas) y se re-indexa al cambiar un archivo |
| **Idioma de las reuniones** | `Automático` / `Español` / `Inglés` | Fijarlo si se sabe: mejora la transcripción. Usar Automático solo si se mezclan idiomas |
| **Notas e instrucciones para la IA** | Contexto estable del cliente (ver plantilla) | Va en **todas** las respuestas de **todas** las reuniones con ese cliente |

### Nivel C — Reunión preparada (una por sesión)

Se crea en **Historial → ＋ Preparar reunión**, y al empezar se elige en el desplegable de reuniones.

| Campo | Qué poner | Notas |
|---|---|---|
| **Título** | Corto y descriptivo: `Kickoff técnico — integración ERP` | Se puede editar al iniciar |
| **Objetivo y agenda** | Qué tiene que lograr el usuario + puntos a cubrir | Orienta cada respuesta hacia el objetivo; el resumen final marca qué puntos se cubrieron y cuáles quedaron pendientes |
| **Instrucciones para la IA** | Reglas específicas de esta reunión | **Prioridad máxima** sobre todo lo demás. Se pueden editar en vivo; aplican desde la siguiente respuesta |
| **Archivos de la reunión** | Documentos que solo valen para esta sesión | Tienen prioridad de búsqueda sobre los del cliente. Si el archivo se modifica, se re-indexa al iniciar |
| **Tipo** | *Normal* (me preguntan: sugiere respuestas) o *Discovery* (yo pregunto: sugiere preguntas) | Ver abajo |

#### Reuniones de discovery (el usuario hace las preguntas)

Si el usuario va a **preguntar** (relevamiento, primera reunión con un cliente, entender un problema), la reunión es de tipo **Discovery**. Cambia qué hay que preparar:

| Campo | Qué poner |
|---|---|
| **Objetivo del discovery** | Qué necesita entender el usuario y para qué (p. ej. "entender cómo gestionan los despachos para dimensionar una propuesta"), más lo que ya se sabe del cliente |
| **Guía de preguntas** | Una pregunta por línea, agrupadas con `# Tema`. Abiertas, una cosa por vez, de lo general a lo específico (presupuesto y decisión al final). 10-18 preguntas. No incluyas lo que ya está en los documentos |
| **Instrucciones para la IA** | Igual que siempre (p. ej. "no menciones precios", "preguntá en inglés") |

Durante la reunión la app marca sola qué preguntas ya respondió el cliente (respondida / parcial / pendiente, con una nota de lo que dijo) y, con el atajo o en modo Auto, sugiere **la próxima pregunta**: una repregunta si la última respuesta quedó vaga, o la pendiente más importante. Al final, el resumen trae los hallazgos pregunta por pregunta y lo que quedó sin responder. Los documentos sirven para preguntar mejor (no para responder), así que conviene adjuntar lo que se sepa del cliente.

---

## 4. Reglas para escribir los documentos

**Formatos aceptados:** `.md`, `.txt`, `.docx`, `.pdf`, `.pptx` (incluye notas del orador), `.xlsx`/`.xlsm`, `.csv`. Máximo 80 MB por archivo. **No hay OCR**: un PDF escaneado o una imagen no aporta nada (queda como "sin texto extraíble"). **Preferí `.md`.**

Para que cada fragmento de ~900 caracteres sirva por sí solo:

1. **Nombre de archivo descriptivo**: `propuesta-comercial-acme-2026.md`, `precios-licencias-acme.md`, `faq-objeciones-seguridad.md`. Nada de `doc1.md` ni `final_v3.md`.
2. **Un tema por sección, con títulos** (`##`). Secciones cortas: idealmente cada respuesta posible entra en menos de ~800 caracteres.
3. **Sin referencias que dependan de otra parte**: en vez de "como dijimos arriba" o "el mismo precio", repetí el dato. Repetí el nombre del producto/cliente en lugar de "este", "lo anterior".
4. **Datos explícitos**: cifras con unidad y moneda, fechas completas, nombres propios, códigos. La búsqueda por palabras exactas los encuentra.
5. **Formato pregunta-respuesta para lo previsible** (es el que mejor se recupera, porque la consulta es literalmente lo que pregunta la otra parte):
   ```markdown
   ## ¿Cuánto tarda la implementación? / How long does implementation take?
   La implementación estándar de Acme Sync tarda 8 semanas: 2 de relevamiento, 4 de configuración y 2 de pruebas. Con integraciones a medida se suman 2 a 4 semanas.
   ```
6. **Bilingüe donde importa**: si la reunión puede ser en inglés, poné los términos clave en ambos idiomas (la búsqueda semántica cruza idiomas, pero los términos exactos ayudan).
7. **Marcá el estado de cada dato** cuando importe: `(confirmado)`, `(estimado, no comprometer)`, `(confidencial: no mencionar)`.
8. **Tablas**: en Excel/CSV la **primera fila tiene que ser el encabezado**; cada fila se indexa como `Columna: valor | Columna: valor`. Una tabla por hoja, sin celdas combinadas ni filas de título encima del encabezado.
9. **Sin relleno**: introducciones de marketing, índices y textos legales largos le quitan lugar a lo útil en los 6 fragmentos.

---

## 5. Reglas para escribir los campos de texto

- **Notas del cliente**: hechos estables y concisos (apuntá a menos de ~1.500 palabras; van en cada respuesta). Quién es quién, rol del usuario, relación, tono, glosario, sensibilidades, límites permanentes.
- **Objetivo y agenda**: el objetivo en una oración + agenda numerada + resultado esperado.
- **Instrucciones de la reunión**: imperativas, concretas y verificables. Bien: "Máximo 2 oraciones. No menciones precios; si preguntan, decí que se envían por escrito esta semana." Mal: "Sé profesional y ayudá."
- **Lo que no se dice va en instrucciones, nunca solo en documentos**: un documento quizás no se recupere, y si se recupera puede filtrar justo lo que no había que decir. Los datos confidenciales directamente no los pongas en documentos.
- No pidas formatos que choquen con el uso en vivo (respuestas largas, varios párrafos): el usuario la lee de reojo mientras habla.

---

## 6. Plantilla del entregable

Entregá exactamente esto, en este orden:

```markdown
# Paquete de sesión: <Cliente> — <Título>

## 0. Qué hacer en la app
- [ ] ¿Cliente nuevo? Crearlo con los datos de la sección 1. ¿Ya existe? Indicar solo qué cambiar en sus notas (o "sin cambios").
- [ ] Guardar los documentos de la sección 3 en: <carpeta del cliente | adjuntar a la reunión | carpeta general>
- [ ] Historial → Preparar reunión → pegar la sección 2.

## 1. Cliente
**Nombre:** <...>
**Idioma de las reuniones:** <Automático | Español | Inglés>
**Notas e instrucciones para la IA:**
    Quién soy yo (el usuario): <rol, empresa, qué represento>
    Cliente: <qué hace, tamaño, industria, situación actual>
    Interlocutores: <nombre — cargo — qué le importa / cómo tratarlo>
    Historia de la relación: <hitos, acuerdos previos, temas pendientes>
    Tono: <formal/informal, tuteo/voseo/usted, idioma>
    Glosario: <siglas y términos internos del cliente → significado>
    Límites permanentes: <qué no comprometer nunca, temas sensibles>

## 2. Reunión
**Título:** <...>
**Objetivo y agenda:**
    Objetivo: <qué tiene que lograr el usuario en una oración>
    Agenda:
    1. <...>
    2. <...>
    Resultado esperado: <decisión, siguiente paso, documento a enviar>
**Instrucciones para la IA:**
    - Idioma de las respuestas: <...>
    - Extensión: <p. ej. máximo 2 oraciones>
    - Mensajes clave a instalar: <...>
    - No mencionar: <...>
    - Si preguntan por <X>: <respuesta o cómo ganar tiempo>
    - Objeciones probables y cómo responderlas: <...>

## 3. Documentos
Por cada archivo: nombre de archivo, ámbito (reunión / cliente / general) y contenido completo.

### `<nombre-descriptivo>.md` — ámbito: <reunión | cliente | general>
<contenido>

## 4. Preguntas probables cubiertas
Lista de preguntas que esperás que hagan, con el archivo/sección que la responde. Marcá las que NO tienen respuesta en los documentos, para que el usuario lo sepa antes de entrar.
```

---

## 7. Qué preguntarle al usuario si falta información

Antes de armar el paquete, pedí lo que falte de esta lista (no inventes datos para completarla):

1. Cliente: nombre, a qué se dedica, ¿es nuevo o ya existe en la app?
2. Quiénes participan del otro lado y qué rol tienen.
3. Rol del usuario en la reunión y qué representa.
4. Objetivo concreto de esta reunión y qué resultado sería un éxito.
5. Idioma de la reunión.
6. Material fuente disponible (propuestas, precios, especificaciones, mails previos, CV…): pedí que lo pegue o adjunte.
7. Qué no se puede decir ni comprometer.
8. Preguntas u objeciones difíciles que anticipa.
9. Preferencias de respuesta: extensión, tono, idioma.

---

## 8. Checklist para el usuario antes de empezar (incluila al final del paquete)

- [ ] Los documentos figuran como **indexados** (pestaña Documentos / detalle de la reunión), no como "error" ni "sin texto extraíble".
- [ ] Probar 2 o 3 preguntas probables en **Documentos → Probar búsqueda** y verificar que aparezca el fragmento correcto.
- [ ] Al iniciar, elegir la **reunión preparada** en el desplegable (no "reunión rápida"), si no, no se usan agenda, instrucciones ni archivos de la reunión.
- [ ] Verificar que se muevan los medidores **Ellos** (audio del sistema) y **Yo** (micrófono).
- [ ] Modo **Manual** (pedir respuesta con `Ctrl+Shift+Espacio`) o **Auto** (responde al detectar una pregunta), según prefiera.
