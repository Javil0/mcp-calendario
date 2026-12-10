# MCP Calendario y Recordatorios (macOS)

Servidor MCP local (stdio) que da a tu IA local (LM Studio / Bionic con Qwen3.5 9B) acceso al **Calendario** y a **Recordatorios** de macOS.

- Pocas herramientas, en español y con parámetros simples, para que un modelo de 9B las use bien.
- **Seguro:** solo lee, crea y marca recordatorios como hechos. **No borra ni edita** nada existente.
- Usa **EventKit** (rápido, entiende eventos repetidos) y, si macOS no da permiso, pasa solo a **AppleScript** como plan B.

## Herramientas

| Herramienta | Qué hace | Parámetros |
|---|---|---|
| `fecha_hoy` | Fecha y hora actuales | — |
| `ver_agenda` | Eventos entre dos fechas | `desde` (def. `hoy`), `hasta` (opcional) |
| `huecos_libres` | Huecos libres de un día | `fecha`, `desde_hora` (09:00), `hasta_hora` (21:00), `minimo_minutos` (30) |
| `crear_evento` | Crea un evento | `titulo`, `fecha`, `hora_inicio` (vacía = todo el día), `duracion_minutos` (60), `calendario`, `lugar`, `notas` |
| `listar_calendarios` | Calendarios y listas de recordatorios | — |
| `ver_recordatorios` | Recordatorios pendientes por fecha | `lista` (opcional), `hasta` (opcional) |
| `crear_recordatorio` | Crea un recordatorio (con aviso si das hora) | `titulo`, `fecha`, `hora`, `lista`, `notas`, `prioridad` (alta/media/baja) |
| `completar_recordatorio` | Lo marca como hecho (no lo borra) | `titulo_o_numero` |

Las fechas aceptan `AAAA-MM-DD`, `DD/MM/AAAA`, `hoy`, `mañana`, `pasado mañana` o un día de la semana (`viernes` = el próximo viernes). Las horas, `HH:MM`.

## Instalación

Necesitas [uv](https://docs.astral.sh/uv/) (gestiona Python y dependencias solo):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Copia la carpeta donde quieras, por ejemplo `~/mcp-calendario`, y prueba los permisos **desde la Terminal**:

```bash
cd ~/mcp-calendario
uv run --script calendario_mcp.py --diagnostico
```

La primera vez descarga dependencias (`mcp`, `pyobjc-framework-EventKit`) y macOS pregunta si la Terminal puede acceder a Calendarios y Recordatorios. Debe acabar con dos `[OK]`.

<details><summary>Sin uv (venv clásico)</summary>

```bash
cd ~/mcp-calendario
python3 -m venv .venv
.venv/bin/pip install "mcp>=2.3,<3" pyobjc-framework-EventKit
.venv/bin/python calendario_mcp.py --diagnostico
```
En `mcp.json` usa entonces `"command": "/Users/TU_USUARIO/mcp-calendario/.venv/bin/python"` y `"args": ["/Users/TU_USUARIO/mcp-calendario/calendario_mcp.py"]`.
</details>

## Conectarlo a LM Studio

En LM Studio: pestaña **Program → Install → Edit mcp.json** (el archivo es `~/.lmstudio/mcp.json`). Añade:

```json
{
  "mcpServers": {
    "calendario": {
      "command": "/Users/TU_USUARIO/.local/bin/uv",
      "args": ["run", "--script", "/Users/TU_USUARIO/mcp-calendario/calendario_mcp.py"],
      "env": { "MCP_CAL_MOTOR": "auto" }
    }
  }
}
```

- Cambia `TU_USUARIO` (míralo con `whoami`). Comprueba la ruta de uv con `which uv`.
- Usa rutas absolutas: LM Studio no carga tu `PATH` de la Terminal.
- En Bionic el bloque es el mismo si usa formato `mcpServers`.

## Permisos de macOS (importante)

macOS da el permiso a **la app que lanza el MCP** (LM Studio), no al script. Lo que dio la Terminal no vale para LM Studio.

1. La primera vez que el modelo use una herramienta, macOS debería preguntar *"LM Studio quiere acceder a tus Calendarios / Recordatorios"*. Pulsa **Permitir** (acceso completo).
2. Si no sale el aviso o ves el error *"macOS no da acceso completo…"*: Ajustes del Sistema → **Privacidad y seguridad → Calendarios** y **→ Recordatorios**, activa LM Studio con **acceso completo** y reinicia LM Studio.
3. **Plan B automático:** si LM Studio no puede pedir el permiso de EventKit (algunas apps no traen los textos de permiso que exige macOS y el sistema lo deniega sin preguntar), el servidor pasa a AppleScript. Entonces macOS pide *"LM Studio quiere controlar Calendario / Recordatorios"* (permiso de **Automatización**). Si lo rechazaste, actívalo en **Privacidad y seguridad → Automatización → LM Studio**.
4. Puedes forzar el motor con `"MCP_CAL_MOTOR": "eventkit"` o `"applescript"`.

Con AppleScript, Calendario y Recordatorios se abren en segundo plano y la agenda tarda algo más; los eventos repetidos pueden no salir en `ver_agenda`.

## Cómo encaja con la skill `diario-personal`

- La skill guarda en Markdown (diario, tareas, exámenes, entrevistas). Este MCP pone avisos en el Mac.
- `fecha_hoy` resuelve el *Paso 1* de la skill (saber la fecha sin inventarla).
- Al registrar un examen o una entrevista, puedes pedir además *"y ponlo en el calendario"* → `crear_evento`.
- Al añadir una tarea con fecha límite, *"y recuérdamelo"* → `crear_recordatorio`.

Ejemplos de uso:
- "¿Qué tengo esta semana?" → `ver_agenda(desde="hoy", hasta="2026-12-17")`
- "¿Cuándo tengo un hueco de 2 horas el martes para estudiar?" → `huecos_libres(fecha="martes", minimo_minutos=120)`
- "Recuérdame enviar el CV a Deloitte el viernes a las 10" → `crear_recordatorio(...)`
- "Ya he enviado el CV" → `completar_recordatorio(titulo_o_numero="enviar el CV")`

## Problemas frecuentes

- **No aparece en LM Studio:** revisa las rutas absolutas y mira los logs del servidor en LM Studio (Developer → logs).
- **"Hay varios que coinciden":** usa el número que da `ver_recordatorios` o el título exacto.
- **Probar sin LM Studio:** `npx @modelcontextprotocol/inspector uv run --script calendario_mcp.py`.
