# Meeting Assistant

Asistente de reuniones para Windows: escucha la reunión, la transcribe localmente (español e inglés) y te sugiere respuestas basadas en **tus documentos locales**, separados por cliente.

## Cómo funciona

```
Audio del sistema (Ellos) ─┐                               ┌─ Documentos del cliente ─┐
                           ├─► VAD ─► Whisper (GPU, local) ─► Transcripción             ├─► Búsqueda híbrida ─► Claude ─► Respuesta sugerida
Micrófono (Yo) ────────────┘                               └─ Documentos generales ───┘      (local)              (API)
```

- **Transcripción 100% local** con `faster-whisper` (`large-v3-turbo` en la GPU NVIDIA, ~0,7 s por frase). El audio nunca sale de tu PC.
- **Documentos por cliente**: cada cliente apunta a una carpeta. Se indexa PDF, Word, PowerPoint, Excel, CSV, TXT y Markdown, y se re-indexa solo cuando cambian los archivos. Además hay una carpeta de **documentos generales** (tu CV, tu empresa) que se usa con todos los clientes.
- **Búsqueda híbrida local**: embeddings multilingües (`paraphrase-multilingual-mpnet`) + BM25, así una pregunta en inglés encuentra un documento en español y viceversa.
- **Respuestas con Claude** (`claude-opus-5-5` por defecto): solo se envían a la API los fragmentos relevantes, la transcripción reciente y el perfil del cliente. Primera palabra en ~1 s.
- **Disparo de respuestas**: *Manual* (por defecto, con atajo) o *Auto* (responde al detectar una pregunta de los demás).
- **Overlay**: la ventana no aparece cuando compartís pantalla en Zoom/Teams/Meet, no tiene ícono en la barra de tareas (se muestra y oculta con `Ctrl+Shift+H`), puede quedar siempre visible y tiene un modo compacto. Las confirmaciones también son internas y quedan ocultas; el único diálogo visible al compartir es el selector de carpetas de Windows.
- **Después de la reunión**: resumen, decisiones, próximos pasos y preguntas abiertas, guardados en el historial del cliente y usados como contexto en las reuniones siguientes.
- **Reuniones de discovery** (cuando el que pregunta sos vos): armás una guía de preguntas (o la genera la IA a partir del objetivo, el cliente y sus documentos); durante la reunión la app marca qué preguntas ya respondieron y te sugiere **la próxima pregunta** —una repregunta si la respuesta quedó vaga, o la pendiente más importante—. El resumen final trae los hallazgos por pregunta y lo que quedó sin responder. Si llegás **sin contexto** (solo un título), la guía arranca con preguntas de orientación sin suponer qué significan los términos, y un panel **"Lo que sabemos hasta ahora"** va anotando quién es quién, qué es cada sistema, siglas y cifras (funciona también sin guía).
- **Notas por cliente**: instrucciones fijas para la IA (tu rol, tono, qué no decir, glosario).

## Instalación

Requisitos: Windows 10/11, Python 3.12, Node.js 20+, y una API key de Anthropic en la variable de entorno `ANTHROPIC_API_KEY`. Una GPU NVIDIA es opcional (sin GPU, usá el modelo Whisper `small` en Configuración).

```bat
setup.bat
```

La primera vez se descargan los modelos (~1,6 GB de Whisper y ~1 GB de embeddings) en `%APPDATA%\MeetingAssistant\models`.

## Uso

```bat
start.bat
```

1. **Configuración** → elegí qué salida de audio escuchar (la que usa Zoom/Teams) y tu micrófono.
2. **Documentos generales** → elegí la carpeta con documentos que aplican a todos los clientes.
3. **＋ Cliente** → nombre, carpeta de documentos, idioma y notas para la IA.
4. *(Opcional)* En **Reuniones** → **＋ Preparar reunión**: título, objetivo y agenda (contexto), **instrucciones para la IA** (órdenes con prioridad sobre las del cliente: idioma, extensión, temas a evitar…; también se pueden cambiar durante la reunión) y archivos sueltos solo para esa reunión (la agenda que te mandaron, una propuesta…). Esos archivos tienen prioridad en la búsqueda y la IA orienta las respuestas al objetivo. Al terminar, el resumen indica qué puntos de la agenda se cubrieron.
   - Si vas a ser vos quien pregunta, elegí **Tipo: Discovery**, escribí el objetivo y la **guía de preguntas** (una por línea, `# Tema` para agrupar) o tocá **✨ Generar con IA**. Para una reunión rápida, elegí *Discovery* en el desplegable de la pestaña Reunión.
5. En la pestaña **Reunión**: elegí la reunión preparada (o *Reunión rápida*) e *Iniciar reunión*; también podés usar *Iniciar ahora* desde la reunión preparada. Cuando te pregunten algo, apretá el atajo (o usá modo Auto).

### Atajos globales (configurables)

| Atajo | Acción |
|---|---|
| `Ctrl+Shift+Space` | Responder ahora (lo último que te preguntaron) |
| `Ctrl+Shift+J` | Discovery: sugerir la próxima pregunta |
| `Ctrl+Shift+M` | Cambiar entre Manual y Auto |
| `Ctrl+Shift+H` | Mostrar / ocultar la ventana |

En discovery, el modo *Auto* sugiere la próxima pregunta cuando el cliente termina de hablar; en la guía podés tocar el círculo para marcar una pregunta a mano o **Preguntar** para que te sugiera cómo formularla, y escribir un tema en el campo de abajo + **Sugerir pregunta**.

También podés escribir una pregunta en el campo de abajo, o tocar **Responder** al lado de cualquier frase de la transcripción. Sin reunión activa, el campo sirve para probar preguntas contra los documentos del cliente.

### Recomendaciones

- Usá **auriculares**: con parlantes el micrófono capta a los demás (la app descarta ese eco, pero funciona mejor con auriculares).
- El audio del sistema captura **todo** lo que suena en la PC: evitá reproducir videos o música durante la reunión.
- Los PDF escaneados (imágenes) no tienen texto extraíble y aparecen como "Sin texto".

## Estructura

```
backend/            API local (FastAPI en 127.0.0.1:8765)
  app/audio.py        captura WASAPI (micrófono + loopback) y segmentación por pausas
  app/transcriber.py  faster-whisper, idioma es/en por interlocutor
  app/parsers.py      extracción de texto por formato y fragmentación
  app/knowledge.py    indexación incremental, vigilancia de carpetas, búsqueda híbrida
  app/llm.py          prompts y llamadas a Claude (respuestas y resúmenes)
  app/meeting.py      orquestación de la reunión en vivo
  app/main.py         endpoints REST + WebSocket de eventos
desktop/            app Electron (ventana, atajos globales, protección de captura)
```

Datos (base SQLite y configuración): `%APPDATA%\MeetingAssistant`. Log del backend: `%APPDATA%\meeting-assistant\backend.log`.
