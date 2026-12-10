# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp>=2.3,<3",
#     "pyobjc-framework-EventKit>=10; sys_platform == 'darwin'",
# ]
# ///
"""MCP local (stdio) para Calendario y Recordatorios de macOS.

Pensado para modelos pequeños (p. ej. Qwen3.5 9B en LM Studio): pocas
herramientas, nombres en español, parámetros simples y respuestas en texto.

Seguro por diseño: solo lee, crea y marca recordatorios como hechos.
No borra ni modifica eventos o recordatorios existentes.

Dos motores:
  - eventkit    (por defecto): rápido, expande eventos repetidos.
  - applescript (plan B): usa osascript con Calendario.app y Recordatorios.app.
Se elige con la variable de entorno MCP_CAL_MOTOR=eventkit|applescript|auto
(auto = EventKit y, si macOS no da permiso, AppleScript).

Uso:
  uv run --script calendario_mcp.py               # arranca el servidor (stdio)
  uv run --script calendario_mcp.py --diagnostico # comprueba permisos y sale
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


# ---------------------------------------------------------------- utilidades

def _sin_tildes(s: str) -> str:
    s = unicodedata.normalize("NFD", s.strip().lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def parse_fecha(texto: str | None, por_defecto: date | None = None) -> date:
    """Acepta AAAA-MM-DD, DD/MM/AAAA, 'hoy', 'mañana', 'pasado mañana' o un día de la semana."""
    hoy = date.today()
    if texto is None or not str(texto).strip():
        return por_defecto or hoy
    t = _sin_tildes(str(texto))
    if t == "hoy":
        return hoy
    if t == "manana":
        return hoy + timedelta(days=1)
    if t == "pasado manana":
        return hoy + timedelta(days=2)
    if t == "ayer":
        return hoy - timedelta(days=1)
    dias = [_sin_tildes(d) for d in DIAS]
    if t in dias:  # el próximo (hoy no cuenta)
        delta = (dias.index(t) - hoy.weekday()) % 7 or 7
        return hoy + timedelta(days=delta)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Fecha no válida: '{texto}'. Usa AAAA-MM-DD, por ejemplo {hoy.isoformat()}.")


def parse_hora(texto: str | None) -> time | None:
    if texto is None or not str(texto).strip():
        return None
    t = str(texto).strip().lower().replace("h", "").replace(".", ":")
    if ":" not in t:
        t += ":00"
    try:
        return datetime.strptime(t, "%H:%M").time()
    except ValueError:
        raise ValueError(f"Hora no válida: '{texto}'. Usa HH:MM, por ejemplo 09:30.")


def fecha_larga(d: date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year} ({d.isoformat()})"


@dataclass
class Evento:
    titulo: str
    inicio: datetime
    fin: datetime
    todo_el_dia: bool
    calendario: str
    lugar: str = ""


@dataclass
class Recordatorio:
    id: str
    titulo: str
    lista: str
    vence: datetime | None
    con_hora: bool
    completado: bool
    prioridad: int = 0
    notas: str = ""


# ---------------------------------------------------------------- EventKit

class SinPermiso(RuntimeError):
    pass


class MotorEventKit:
    nombre = "eventkit"

    def __init__(self) -> None:
        import EventKit  # noqa: F401  (pyobjc)
        import Foundation  # noqa: F401
        self.EK = EventKit
        self.NS = Foundation
        self.store = EventKit.EKEventStore.alloc().init()
        self._permiso = {0: False, 1: False}

    # --- permisos
    def _estado(self, tipo: int) -> int:
        return int(self.EK.EKEventStore.authorizationStatusForEntityType_(tipo))

    def asegurar_permiso(self, tipo: int) -> None:
        """tipo 0 = eventos, 1 = recordatorios. Pide permiso si aún no se ha decidido."""
        if self._permiso[tipo]:
            return
        estado = self._estado(tipo)
        # 3 = FullAccess/Authorized, 4 = WriteOnly, 2 = Denied, 1 = Restricted, 0 = NotDetermined
        if estado == 0:
            hecho = threading.Event()
            res = {"ok": False}

            def fin(concedido, error):
                res["ok"] = bool(concedido)
                hecho.set()

            if tipo == 0 and hasattr(self.store, "requestFullAccessToEventsWithCompletion_"):
                self.store.requestFullAccessToEventsWithCompletion_(fin)
            elif tipo == 1 and hasattr(self.store, "requestFullAccessToRemindersWithCompletion_"):
                self.store.requestFullAccessToRemindersWithCompletion_(fin)
            else:
                self.store.requestAccessToEntityType_completion_(tipo, fin)
            hecho.wait(60)
            estado = self._estado(tipo)
            # tras conceder, el store hay que recrearlo para que vea los datos
            self.store = self.EK.EKEventStore.alloc().init()
        if estado != 3:
            que = "Calendarios" if tipo == 0 else "Recordatorios"
            raise SinPermiso(
                f"macOS no da acceso completo a {que} (estado {estado}). "
                f"Actívalo en Ajustes del Sistema > Privacidad y seguridad > {que} "
                f"para la app que lanza el MCP (LM Studio) y reiníciala.")
        self._permiso[tipo] = True

    # --- conversión de fechas
    def _ns(self, dt: datetime):
        return self.NS.NSDate.dateWithTimeIntervalSince1970_(dt.timestamp())

    @staticmethod
    def _py(nsdate) -> datetime:
        return datetime.fromtimestamp(nsdate.timeIntervalSince1970())

    def _calendario(self, tipo: int, nombre: str | None):
        cals = list(self.store.calendarsForEntityType_(tipo))
        if nombre:
            n = _sin_tildes(nombre)
            for c in cals:
                if _sin_tildes(str(c.title())) == n:
                    return c
            nombres = ", ".join(str(c.title()) for c in cals)
            raise ValueError(f"No existe '{nombre}'. Opciones: {nombres}")
        return (self.store.defaultCalendarForNewEvents() if tipo == 0
                else self.store.defaultCalendarForNewReminders())

    # --- calendario
    def calendarios(self) -> list[tuple[str, bool]]:
        self.asegurar_permiso(0)
        return [(str(c.title()), bool(c.allowsContentModifications()))
                for c in self.store.calendarsForEntityType_(0)]

    def eventos(self, desde: datetime, hasta: datetime) -> list[Evento]:
        self.asegurar_permiso(0)
        pred = self.store.predicateForEventsWithStartDate_endDate_calendars_(
            self._ns(desde), self._ns(hasta), None)
        out = []
        for e in self.store.eventsMatchingPredicate_(pred) or []:
            out.append(Evento(
                titulo=str(e.title() or "(sin título)"),
                inicio=self._py(e.startDate()),
                fin=self._py(e.endDate()),
                todo_el_dia=bool(e.isAllDay()),
                calendario=str(e.calendar().title()),
                lugar=str(e.location() or ""),
            ))
        return sorted(out, key=lambda x: (not x.todo_el_dia, x.inicio))

    def crear_evento(self, titulo, inicio, fin, todo_el_dia, calendario, lugar, notas) -> str:
        self.asegurar_permiso(0)
        cal = self._calendario(0, calendario)
        ev = self.EK.EKEvent.eventWithEventStore_(self.store)
        ev.setTitle_(titulo)
        ev.setStartDate_(self._ns(inicio))
        ev.setEndDate_(self._ns(fin))
        ev.setAllDay_(todo_el_dia)
        ev.setCalendar_(cal)
        if lugar:
            ev.setLocation_(lugar)
        if notas:
            ev.setNotes_(notas)
        ok, err = self.store.saveEvent_span_error_(ev, 0, None)
        if not ok:
            raise RuntimeError(f"No se pudo guardar el evento: {err}")
        return str(cal.title())

    # --- recordatorios
    def listas(self) -> list[str]:
        self.asegurar_permiso(1)
        return [str(c.title()) for c in self.store.calendarsForEntityType_(1)]

    def _fetch(self, pred) -> list:
        hecho = threading.Event()
        res: dict = {"r": []}

        def fin(recs):
            res["r"] = list(recs or [])
            hecho.set()

        self.store.fetchRemindersMatchingPredicate_completion_(pred, fin)
        hecho.wait(30)
        return res["r"]

    def _a_py(self, r) -> Recordatorio:
        comp = r.dueDateComponents()
        vence, con_hora = None, False
        if comp is not None:
            y, m, d = comp.year(), comp.month(), comp.day()
            hh, mm = comp.hour(), comp.minute()
            con_hora = 0 <= hh < 24
            vence = datetime(y, m, d, hh if con_hora else 0, mm if 0 <= mm < 60 else 0)
        return Recordatorio(
            id=str(r.calendarItemIdentifier()),
            titulo=str(r.title() or "(sin título)"),
            lista=str(r.calendar().title()),
            vence=vence, con_hora=con_hora,
            completado=bool(r.isCompleted()),
            prioridad=int(r.priority()),
            notas=str(r.notes() or ""),
        )

    def pendientes(self, lista: str | None) -> list[Recordatorio]:
        self.asegurar_permiso(1)
        cals = [self._calendario(1, lista)] if lista else None
        pred = self.store.predicateForIncompleteRemindersWithDueDateStarting_ending_calendars_(
            None, None, cals)
        return [self._a_py(r) for r in self._fetch(pred)]

    def crear_recordatorio(self, titulo, fecha, hora, lista, notas, prioridad) -> str:
        self.asegurar_permiso(1)
        cal = self._calendario(1, lista)
        r = self.EK.EKReminder.reminderWithEventStore_(self.store)
        r.setTitle_(titulo)
        r.setCalendar_(cal)
        if notas:
            r.setNotes_(notas)
        r.setPriority_(prioridad)
        if fecha:
            comp = self.NS.NSDateComponents.alloc().init()
            comp.setYear_(fecha.year)
            comp.setMonth_(fecha.month)
            comp.setDay_(fecha.day)
            if hora:
                comp.setHour_(hora.hour)
                comp.setMinute_(hora.minute)
                aviso = datetime.combine(fecha, hora)
                r.addAlarm_(self.EK.EKAlarm.alarmWithAbsoluteDate_(self._ns(aviso)))
            r.setDueDateComponents_(comp)
        ok, err = self.store.saveReminder_commit_error_(r, True, None)
        if not ok:
            raise RuntimeError(f"No se pudo guardar el recordatorio: {err}")
        return str(cal.title())

    def completar(self, rid: str) -> None:
        self.asegurar_permiso(1)
        r = self.store.calendarItemWithIdentifier_(rid)
        if r is None:
            raise ValueError("No encuentro ese recordatorio.")
        r.setCompleted_(True)
        ok, err = self.store.saveReminder_commit_error_(r, True, None)
        if not ok:
            raise RuntimeError(f"No se pudo completar: {err}")


# ---------------------------------------------------------------- AppleScript (plan B)

_AS_FECHA = '''
on mkdate(y, m, d, s)
    set dt to current date
    set day of dt to 1
    set year of dt to (y as integer)
    set month of dt to (m as integer)
    set day of dt to (d as integer)
    set time of dt to (s as integer)
    return dt
end mkdate
on iso(dt)
    if dt is missing value then return ""
    return (dt as «class isot» as string)
end iso
on txt(v)
    if v is missing value then return ""
    return v as text
end txt
'''


def _osa(script: str, *args: str, timeout: int = 60) -> str:
    p = subprocess.run(["osascript", "-e", _AS_FECHA + script, *[str(a) for a in args]],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        err = p.stderr.strip()
        if "-1743" in err or "not allowed" in err.lower() or "no está autoriz" in err.lower():
            raise SinPermiso(
                "macOS no deja controlar la app por AppleScript. Actívalo en Ajustes del Sistema > "
                "Privacidad y seguridad > Automatización (LM Studio → Calendario/Recordatorios).")
        raise RuntimeError(f"AppleScript falló: {err}")
    return p.stdout


def _dt_args(dt: datetime) -> list[str]:
    return [str(dt.year), str(dt.month), str(dt.day),
            str(dt.hour * 3600 + dt.minute * 60 + dt.second)]


SEP = "␞"  # separador de campos poco probable en textos


class MotorAppleScript:
    nombre = "applescript"

    def asegurar_permiso(self, tipo: int) -> None:
        if tipo == 0:
            _osa('tell application "Calendar" to count calendars')
        else:
            _osa('tell application "Reminders" to count lists')

    def calendarios(self):
        out = _osa(f'''on run argv
            set r to ""
            tell application "Calendar"
                repeat with c in calendars
                    set r to r & (name of c) & "{SEP}" & (writable of c) & linefeed
                end repeat
            end tell
            return r
        end run''')
        res = []
        for linea in out.splitlines():
            if SEP in linea:
                n, w = linea.split(SEP, 1)
                res.append((n, w.strip() == "true"))
        return res

    def eventos(self, desde, hasta):
        out = _osa(f'''on run argv
            set d1 to my mkdate(item 1 of argv, item 2 of argv, item 3 of argv, item 4 of argv)
            set d2 to my mkdate(item 5 of argv, item 6 of argv, item 7 of argv, item 8 of argv)
            set r to ""
            tell application "Calendar"
                repeat with c in calendars
                    set cn to name of c
                    repeat with e in (every event of c whose start date < d2 and end date > d1)
                        set r to r & my txt(summary of e) & "{SEP}" & my iso(start date of e) & "{SEP}" & my iso(end date of e) & "{SEP}" & (allday event of e) & "{SEP}" & cn & "{SEP}" & my txt(location of e) & linefeed
                    end repeat
                end repeat
            end tell
            return r
        end run''', *_dt_args(desde), *_dt_args(hasta), timeout=120)
        res = []
        for linea in out.splitlines():
            p = linea.split(SEP)
            if len(p) == 6:
                res.append(Evento(p[0] or "(sin título)", datetime.fromisoformat(p[1]),
                                  datetime.fromisoformat(p[2]), p[3] == "true", p[4], p[5]))
        return sorted(res, key=lambda x: (not x.todo_el_dia, x.inicio))

    def crear_evento(self, titulo, inicio, fin, todo_el_dia, calendario, lugar, notas):
        return _osa('''on run argv
            set d1 to my mkdate(item 1 of argv, item 2 of argv, item 3 of argv, item 4 of argv)
            set d2 to my mkdate(item 5 of argv, item 6 of argv, item 7 of argv, item 8 of argv)
            set calNombre to item 10 of argv
            tell application "Calendar"
                if calNombre is "" then
                    set c to first calendar whose writable is true
                else
                    set c to calendar calNombre
                end if
                set e to make new event at end of events of c with properties {summary:(item 9 of argv), start date:d1, end date:d2, allday event:((item 13 of argv) is "1")}
                if (item 11 of argv) is not "" then set location of e to (item 11 of argv)
                if (item 12 of argv) is not "" then set description of e to (item 12 of argv)
                return name of c
            end tell
        end run''', *_dt_args(inicio), *_dt_args(fin), titulo, calendario or "",
                    lugar or "", notas or "", "1" if todo_el_dia else "0").strip()

    def listas(self):
        return [l for l in _osa('''on run argv
            set r to ""
            tell application "Reminders"
                repeat with l in lists
                    set r to r & (name of l) & linefeed
                end repeat
            end tell
            return r
        end run''').splitlines() if l]

    def pendientes(self, lista):
        out = _osa(f'''on run argv
            set filtro to item 1 of argv
            set r to ""
            tell application "Reminders"
                repeat with l in lists
                    set ln to name of l
                    if filtro is "" or ln is filtro then
                        repeat with x in (reminders of l whose completed is false)
                            set r to r & (id of x) & "{SEP}" & my txt(name of x) & "{SEP}" & ln & "{SEP}" & my iso(due date of x) & "{SEP}" & (priority of x) & linefeed
                        end repeat
                    end if
                end repeat
            end tell
            return r
        end run''', lista or "", timeout=120)
        res = []
        for linea in out.splitlines():
            p = linea.split(SEP)
            if len(p) == 5:
                v = datetime.fromisoformat(p[3]) if p[3] else None
                res.append(Recordatorio(p[0], p[1] or "(sin título)", p[2], v,
                                        bool(v and (v.hour or v.minute)), False, int(p[4] or 0)))
        return res

    def crear_recordatorio(self, titulo, fecha, hora, lista, notas, prioridad):
        dt = datetime.combine(fecha, hora or time(9, 0)) if fecha else None
        return _osa('''on run argv
            set listaNombre to item 2 of argv
            tell application "Reminders"
                if listaNombre is "" then
                    set l to default list
                else
                    set l to list listaNombre
                end if
                set x to make new reminder at end of reminders of l with properties {name:(item 1 of argv), priority:((item 4 of argv) as integer)}
                if (item 3 of argv) is not "" then set body of x to (item 3 of argv)
                if (item 5 of argv) is "1" then
                    set d to my mkdate(item 6 of argv, item 7 of argv, item 8 of argv, item 9 of argv)
                    if (item 10 of argv) is "1" then
                        set due date of x to d
                    else
                        set allday due date of x to d
                    end if
                end if
                return name of l
            end tell
        end run''', titulo, lista or "", notas or "", str(prioridad), "1" if dt else "0",
                    *(_dt_args(dt) if dt else ["0", "0", "0", "0"]), "1" if hora else "0").strip()

    def completar(self, rid):
        _osa('''on run argv
            tell application "Reminders"
                set completed of (first reminder whose id is (item 1 of argv)) to true
            end tell
        end run''', rid)


# ---------------------------------------------------------------- selección de motor

_motor = None


def motor():
    global _motor
    if _motor is not None:
        return _motor
    pref = os.environ.get("MCP_CAL_MOTOR", "auto").lower()
    if pref == "applescript":
        _motor = MotorAppleScript()
    elif pref == "eventkit":
        _motor = MotorEventKit()
    else:
        _motor = _MotorAuto()
    return _motor


class _MotorAuto:
    """EventKit primero; si macOS no da permiso, pasa a AppleScript para ese tipo de datos."""

    def __init__(self):
        try:
            self.ek = MotorEventKit()
        except ImportError:
            self.ek = None
        self.osa = MotorAppleScript()
        self.elegido: dict[int, object] = {}

    @property
    def nombre(self):
        return ", ".join(f"{'calendario' if k == 0 else 'recordatorios'}={v.nombre}"
                         for k, v in self.elegido.items()) or "auto"

    def _m(self, tipo):
        if tipo not in self.elegido:
            if self.ek is not None:
                try:
                    self.ek.asegurar_permiso(tipo)
                    self.elegido[tipo] = self.ek
                    return self.ek
                except SinPermiso:
                    pass
            self.elegido[tipo] = self.osa
        return self.elegido[tipo]

    def asegurar_permiso(self, tipo):
        self._m(tipo).asegurar_permiso(tipo)

    def calendarios(self): return self._m(0).calendarios()
    def eventos(self, *a): return self._m(0).eventos(*a)
    def crear_evento(self, *a): return self._m(0).crear_evento(*a)
    def listas(self): return self._m(1).listas()
    def pendientes(self, *a): return self._m(1).pendientes(*a)
    def crear_recordatorio(self, *a): return self._m(1).crear_recordatorio(*a)
    def completar(self, *a): return self._m(1).completar(*a)


# ---------------------------------------------------------------- formato

def _fmt_evento(e: Evento, varios_dias: bool) -> str:
    pre = f"{e.inicio.date().isoformat()} " if varios_dias else ""
    if e.todo_el_dia:
        h = "todo el día"
    else:
        h = f"{e.inicio:%H:%M}-{e.fin:%H:%M}"
    extra = f" · {e.lugar}" if e.lugar else ""
    return f"- {pre}{h} | {e.titulo} [{e.calendario}]{extra}"


def _fmt_rec(r: Recordatorio, n: int) -> str:
    if r.vence:
        v = r.vence.strftime("%Y-%m-%d %H:%M") if r.con_hora else r.vence.date().isoformat()
        aviso = " ⚠️" if r.vence.date() <= date.today() else ""
    else:
        v, aviso = "sin fecha", ""
    prio = {1: " !!!", 5: " !!", 9: " !"}.get(r.prioridad, "")
    return f"{n}. {r.titulo} | {v}{aviso} | lista: {r.lista}{prio}"


PRIORIDADES = {"alta": 1, "media": 5, "baja": 9, "ninguna": 0, "": 0}


# ---------------------------------------------------------------- servidor MCP

def crear_servidor():
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    lectura = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
    escritura = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)

    import functools

    def _seguro(fn):
        """Devuelve los errores como texto claro en vez de un error genérico."""
        @functools.wraps(fn)
        def envuelta(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as e:  # noqa: BLE001
                return f"Error: {e}"
        return envuelta

    srv = MCPServer(
        "calendario",
        instructions=(
            "Calendario y Recordatorios de macOS. Responde en español. "
            "Usa fecha_hoy si no sabes qué día es. Fechas AAAA-MM-DD u 'hoy'/'mañana'; horas HH:MM. "
            "Eventos = citas con hora (clases, exámenes, entrevistas). "
            "Recordatorios = cosas por hacer. No se puede borrar nada."),
    )

    @srv.tool(annotations=lectura)
    @_seguro
    def fecha_hoy() -> str:
        """Devuelve la fecha y hora actuales. Úsala antes de calcular 'mañana', 'el viernes', etc."""
        ahora = datetime.now()
        return f"Hoy es {fecha_larga(ahora.date())}, son las {ahora:%H:%M}."

    @srv.tool(annotations=lectura)
    @_seguro
    def ver_agenda(desde: str = "hoy", hasta: str = "") -> str:
        """Lista los eventos del calendario entre dos fechas (incluidas).
        desde: AAAA-MM-DD o 'hoy'/'mañana'. hasta: AAAA-MM-DD; si se deja vacío, solo el día 'desde'.
        Ejemplo semana: desde='hoy', hasta='2026-12-17'."""
        d1 = parse_fecha(desde)
        d2 = parse_fecha(hasta, d1)
        if d2 < d1:
            d1, d2 = d2, d1
        if (d2 - d1).days > 62:
            return "Rango demasiado grande: pide como máximo 2 meses."
        evs = motor().eventos(datetime.combine(d1, time()), datetime.combine(d2 + timedelta(days=1), time()))
        rango = fecha_larga(d1) if d1 == d2 else f"{d1.isoformat()} a {d2.isoformat()}"
        if not evs:
            return f"No hay eventos ({rango})."
        return f"Eventos ({rango}):\n" + "\n".join(_fmt_evento(e, d1 != d2) for e in evs)

    @srv.tool(annotations=lectura)
    @_seguro
    def huecos_libres(fecha: str = "hoy", desde_hora: str = "09:00", hasta_hora: str = "21:00",
                      minimo_minutos: int = 30) -> str:
        """Busca huecos libres en un día entre desde_hora y hasta_hora.
        Ignora eventos de todo el día. minimo_minutos: duración mínima del hueco."""
        d = parse_fecha(fecha)
        ini = datetime.combine(d, parse_hora(desde_hora) or time(9))
        fin = datetime.combine(d, parse_hora(hasta_hora) or time(21))
        if d == date.today():
            ini = max(ini, datetime.now().replace(second=0, microsecond=0))
        ocupados = sorted((max(e.inicio, ini), min(e.fin, fin))
                          for e in motor().eventos(ini, fin) if not e.todo_el_dia)
        huecos, cursor = [], ini
        for a, b in ocupados:
            if a > cursor:
                huecos.append((cursor, a))
            cursor = max(cursor, b)
        if fin > cursor:
            huecos.append((cursor, fin))
        huecos = [(a, b) for a, b in huecos if (b - a) >= timedelta(minutes=minimo_minutos)]
        if not huecos:
            return f"No hay huecos de {minimo_minutos} min o más el {fecha_larga(d)}."
        lineas = [f"- {a:%H:%M}-{b:%H:%M} ({int((b - a).total_seconds() // 60)} min)" for a, b in huecos]
        return f"Huecos libres el {fecha_larga(d)}:\n" + "\n".join(lineas)

    @srv.tool(annotations=escritura)
    @_seguro
    def crear_evento(titulo: str, fecha: str, hora_inicio: str = "", duracion_minutos: int = 60,
                     calendario: str = "", lugar: str = "", notas: str = "") -> str:
        """Crea un evento en el calendario. Nunca borra ni cambia otros eventos.
        fecha: AAAA-MM-DD o 'mañana'. hora_inicio: HH:MM; vacía = evento de todo el día.
        calendario: nombre exacto (ver listar_calendarios); vacío = el de por defecto."""
        d = parse_fecha(fecha)
        h = parse_hora(hora_inicio)
        if h is None:
            ini, fin, todo = datetime.combine(d, time()), datetime.combine(d + timedelta(days=1), time()), True
        else:
            ini = datetime.combine(d, h)
            fin, todo = ini + timedelta(minutes=max(5, int(duracion_minutos))), False
        cal = motor().crear_evento(titulo.strip(), ini, fin, todo, calendario or None, lugar, notas)
        cuando = "todo el día" if todo else f"{ini:%H:%M}-{fin:%H:%M}"
        return f"Creado: '{titulo}' el {fecha_larga(d)}, {cuando}, en el calendario '{cal}'."

    @srv.tool(annotations=lectura)
    @_seguro
    def listar_calendarios() -> str:
        """Lista los calendarios y las listas de recordatorios disponibles."""
        m = motor()
        partes = []
        try:
            cals = m.calendarios()
            partes.append("Calendarios:\n" + "\n".join(
                f"- {n}" + ("" if w else " (solo lectura)") for n, w in cals))
        except SinPermiso as e:
            partes.append(f"Calendarios: {e}")
        try:
            partes.append("Listas de recordatorios:\n" + "\n".join(f"- {n}" for n in m.listas()))
        except SinPermiso as e:
            partes.append(f"Recordatorios: {e}")
        return "\n\n".join(partes)

    @srv.tool(annotations=lectura)
    @_seguro
    def ver_recordatorios(lista: str = "", hasta: str = "") -> str:
        """Lista los recordatorios pendientes (no completados), ordenados por fecha.
        lista: nombre de la lista; vacío = todas. hasta: AAAA-MM-DD para ver solo los que vencen
        hasta ese día (incluye vencidos); vacío = todos, también los que no tienen fecha.
        El número de cada línea sirve para completar_recordatorio."""
        recs = motor().pendientes(lista or None)
        if hasta:
            tope = parse_fecha(hasta)
            recs = [r for r in recs if r.vence and r.vence.date() <= tope]
        recs.sort(key=lambda r: (r.vence is None, r.vence or datetime.max))
        _ultima_lista.clear()
        _ultima_lista.extend(recs)
        if not recs:
            return "No hay recordatorios pendientes."
        return "Recordatorios pendientes:\n" + "\n".join(_fmt_rec(r, i + 1) for i, r in enumerate(recs))

    @srv.tool(annotations=escritura)
    @_seguro
    def crear_recordatorio(titulo: str, fecha: str = "", hora: str = "", lista: str = "",
                           notas: str = "", prioridad: str = "") -> str:
        """Crea un recordatorio. Nunca borra ni cambia otros.
        fecha: AAAA-MM-DD o 'mañana' (opcional). hora: HH:MM (opcional; si se da, avisa a esa hora).
        lista: nombre de la lista; vacío = la de por defecto. prioridad: alta, media, baja o vacío."""
        d = parse_fecha(fecha) if fecha.strip() else None
        h = parse_hora(hora) if d else None
        p = PRIORIDADES.get(_sin_tildes(prioridad or ""), 0)
        l = motor().crear_recordatorio(titulo.strip(), d, h, lista or None, notas, p)
        cuando = ""
        if d:
            cuando = f" para el {fecha_larga(d)}" + (f" a las {h:%H:%M}" if h else "")
        return f"Creado recordatorio '{titulo}'{cuando} en la lista '{l}'."

    @srv.tool(annotations=escritura)
    @_seguro
    def completar_recordatorio(titulo_o_numero: str) -> str:
        """Marca como hecho un recordatorio pendiente (no lo borra).
        titulo_o_numero: el número que dio ver_recordatorios, o el título (o parte única del título)."""
        q = str(titulo_o_numero).strip()
        candidatos: list[Recordatorio]
        if q.isdigit() and _ultima_lista and 1 <= int(q) <= len(_ultima_lista):
            candidatos = [_ultima_lista[int(q) - 1]]
        else:
            n = _sin_tildes(q)
            todos = motor().pendientes(None)
            exactos = [r for r in todos if _sin_tildes(r.titulo) == n]
            candidatos = exactos or [r for r in todos if n in _sin_tildes(r.titulo)]
        if not candidatos:
            return f"No encuentro ningún recordatorio pendiente que coincida con '{q}'."
        if len(candidatos) > 1:
            return ("Hay varios que coinciden; repite con el título exacto:\n" +
                    "\n".join(_fmt_rec(r, i + 1) for i, r in enumerate(candidatos[:10])))
        r = candidatos[0]
        motor().completar(r.id)
        return f"Hecho: '{r.titulo}' (lista {r.lista}) marcado como completado."

    return srv


_ultima_lista: list[Recordatorio] = []


def diagnostico() -> int:
    print(f"Python {sys.version.split()[0]} · plataforma {sys.platform}")
    print(f"Hoy: {fecha_larga(date.today())}")
    m = motor()
    ok = True
    for tipo, que in ((0, "Calendario"), (1, "Recordatorios")):
        try:
            m.asegurar_permiso(tipo)
            n = len(m.calendarios()) if tipo == 0 else len(m.listas())
            print(f"[OK] {que}: acceso concedido ({n} {'calendarios' if tipo == 0 else 'listas'}).")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"[X]  {que}: {e}")
    print(f"Motor usado: {m.nombre}")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--diagnostico" in sys.argv:
        sys.exit(diagnostico())
    if "--json-herramientas" in sys.argv:  # útil para depurar
        import asyncio
        tools = asyncio.run(crear_servidor().list_tools())
        print(json.dumps([t.name for t in tools], ensure_ascii=False))
        sys.exit(0)
    crear_servidor().run()
