#!/usr/bin/env python3
"""Vigila un cargador Wallbox y lo reinicia cuando falla.

Lee el estado desde la nube de Wallbox (librería no oficial "wallbox", la misma
que usa Home Assistant), decide si hace falta reiniciar, aplica límites
anti-bucle, avisa por correo (Resend) y por ntfy, y guarda su estado en
state.json.

El repositorio es público: este script nunca imprime contraseñas, tokens,
correos ni el ID del cargador.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TZ_CHILE = ZoneInfo("America/Santiago")
STATE_FILE = Path(os.environ.get("STATE_FILE") or Path(__file__).with_name("state.json"))

# Códigos de estado de la API de Wallbox (status_id), con la misma agrupación
# que usa la integración de Home Assistant.
ESTADOS = {
    0: "Desconectado",
    14: "Error",
    15: "Error",
    161: "Listo (sin auto)",
    162: "Listo (sin auto)",
    163: "Desconectado",
    164: "Esperando (auto conectado, sin cargar)",
    165: "Bloqueado",
    166: "Actualizando firmware",
    177: "Carga programada: esperando horario",
    178: "Pausada",
    179: "Carga programada: esperando horario",
    180: "Esperando demanda del auto (batería llena)",
    181: "Esperando demanda del auto (batería llena)",
    182: "Pausada",
    183: "En cola (power sharing)",
    184: "En cola (power sharing)",
    185: "En cola (Power Boost: poca potencia disponible)",
    186: "En cola (Power Boost: poca potencia disponible)",
    187: "Falla de comunicación con el medidor (MID failed)",
    188: "Esperando: margen de seguridad del medidor",
    189: "En cola (Eco-Smart)",
    193: "Cargando",
    194: "Cargando",
    195: "Cargando",
    196: "Descargando",
    209: "Bloqueado",
    210: "Bloqueado (auto conectado)",
}

CODIGOS_CARGANDO = {193, 194, 195}
# Estados con el auto enchufado.
CODIGOS_AUTO_CONECTADO = {164, *range(177, 190), 193, 194, 195, 196, 210}


def _set_env(nombre: str, defecto: set[int]) -> set[int]:
    valor = os.environ.get(nombre, "").strip()
    if not valor:
        return set(defecto)
    return {int(x) for x in valor.replace(" ", "").split(",") if x}


def _int_env(nombre: str, defecto: int) -> int:
    valor = os.environ.get(nombre, "").strip()
    return int(valor) if valor else defecto


# Estados que se tratan como falla y se reinician de inmediato.
CODIGOS_ERROR = _set_env("CODIGOS_ERROR", {14, 15, 187})
# Estados que cuentan como "auto conectado y sin cargar sin razón normal".
# No incluye: batería llena (180/181), pausa (178/182), programada (177/179),
# colas de power sharing / Power Boost / Eco-Smart (183-186, 188, 189).
CODIGOS_SIN_CARGAR = _set_env("CODIGOS_SIN_CARGAR", {164})
# Estados en que el cargador no tiene conexión con la nube de Wallbox.
CODIGOS_SIN_CONEXION = _set_env("CODIGOS_SIN_CONEXION", {0})

MAX_REINICIOS_HORA = _int_env("MAX_REINICIOS_HORA", 1)
MAX_REINICIOS_DIA = _int_env("MAX_REINICIOS_DIA", 3)
REVISIONES_SIN_CARGAR = _int_env("REVISIONES_SIN_CARGAR", 2)
FALLOS_LOGIN_ALERTA = _int_env("FALLOS_LOGIN_ALERTA", 3)
HORAS_ENTRE_ALERTAS = _int_env("HORAS_ENTRE_ALERTAS", 6)
MINUTOS_SIN_CONEXION = _int_env("MINUTOS_SIN_CONEXION", 60)
VOLTAJE = _int_env("VOLTAJE", 220)
POTENCIA_MINIMA_KW = 0.1  # "Cargando" con menos que esto cuenta como sin cargar.

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() not in {"false", "0", "no"}

# Valores que nunca deben aparecer en los logs.
_SECRETOS = [
    os.environ.get(n, "")
    for n in ("WALLBOX_USER", "WALLBOX_PASSWORD", "WALLBOX_CHARGER_ID",
              "RESEND_API_KEY", "ALERT_EMAIL", "NTFY_TOPIC")
]


def limpiar(texto: object) -> str:
    """Quita secretos y datos personales de un texto antes de imprimirlo."""
    s = str(texto)
    for secreto in _SECRETOS:
        if secreto and len(secreto) >= 3:
            s = s.replace(secreto, "***")
    return s


def ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


def hora_chile(t: datetime) -> str:
    return t.astimezone(TZ_CHILE).strftime("%d-%m-%Y %H:%M")


def log(msg: str) -> None:
    print(f"[{hora_chile(ahora_utc())}] {limpiar(msg)}", flush=True)


def resumen_github(linea: str) -> None:
    ruta = os.environ.get("GITHUB_STEP_SUMMARY")
    if ruta:
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(limpiar(linea) + "\n")


# ---------------------------------------------------------------- estado

ESTADO_INICIAL = {
    "version": 1,
    "latido": None,
    "ultimo_codigo": None,
    "revisiones_sin_cargar": 0,
    "en_incidente": False,
    "fallos_login": 0,
    "fallos_lectura": 0,
    "reinicios": [],
    "incidentes": [],
    "reinicio_por_verificar": None,
    "sin_conexion_desde": None,
    "aviso_sin_conexion": False,
    "ultimas_alertas": {},
}


def cargar_estado() -> dict:
    estado = json.loads(json.dumps(ESTADO_INICIAL))
    if STATE_FILE.exists():
        try:
            estado.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError) as e:
            log(f"AVISO: state.json ilegible ({e}); parto de cero.")
    return estado


def guardar_estado(estado: dict, t: datetime) -> None:
    # Se borra la historia de más de 7 días para que el archivo no crezca.
    limite = t - timedelta(days=7)
    for clave in ("reinicios", "incidentes"):
        estado[clave] = [x for x in estado[clave] if parse_t(x["t"]) >= limite]
    estado["ultimas_alertas"] = {
        k: v for k, v in estado["ultimas_alertas"].items() if parse_t(v) >= limite
    }
    # Un "latido" diario asegura al menos un commit al día (GitHub pausa los
    # workflows programados tras 60 días sin actividad en el repo). El resto
    # del archivo sólo cambia cuando pasa algo, así no hay 96 commits diarios.
    estado["latido"] = t.astimezone(TZ_CHILE).strftime("%Y-%m-%d")
    STATE_FILE.write_text(
        json.dumps(estado, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def parse_t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def reinicios_en(estado: dict, t: datetime, horas: int) -> list[dict]:
    """Reinicios del mismo modo (prueba o real) en las últimas `horas`."""
    desde = t - timedelta(hours=horas)
    return [
        r for r in estado["reinicios"]
        if parse_t(r["t"]) >= desde and bool(r.get("prueba")) == DRY_RUN
    ]


def incidentes_en(estado: dict, t: datetime, horas: int) -> list[dict]:
    desde = t - timedelta(hours=horas)
    return [
        i for i in estado["incidentes"]
        if parse_t(i["t"]) >= desde and bool(i.get("prueba")) == DRY_RUN
    ]


# ---------------------------------------------------------------- alertas

class Alertas:
    def __init__(self, estado: dict, t: datetime):
        self.estado = estado
        self.t = t

    def enviar(self, clave: str, titulo: str, cuerpo: str,
               prioridad: str = "default", unica: bool = False) -> None:
        """Envía correo y ntfy. Si no es `unica`, respeta la pausa de 6 h por clave."""
        ultima = self.estado["ultimas_alertas"].get(clave)
        if not unica and ultima:
            if self.t - parse_t(ultima) < timedelta(hours=HORAS_ENTRE_ALERTAS):
                log(f"Alerta '{clave}' omitida: ya se envió hace menos de {HORAS_ENTRE_ALERTAS} h.")
                return
        if DRY_RUN:
            titulo = f"[PRUEBA] {titulo}"
            cuerpo += "\n\nModo prueba (DRY_RUN): no se reinició nada de verdad."
        cuerpo += f"\n\nHora: {hora_chile(self.t)} (Chile)"

        ok_correo = self._correo(titulo, cuerpo)
        ok_ntfy = self._ntfy(titulo, cuerpo, prioridad)
        if ok_correo or ok_ntfy:
            self.estado["ultimas_alertas"][clave] = iso(self.t)
        log(f"Alerta '{clave}': correo={'ok' if ok_correo else 'no'}, ntfy={'ok' if ok_ntfy else 'no'}.")

    def _correo(self, titulo: str, cuerpo: str) -> bool:
        clave = os.environ.get("RESEND_API_KEY")
        destino = os.environ.get("ALERT_EMAIL")
        if not clave or not destino:
            return False
        remitente = os.environ.get("RESEND_FROM") or "Wallbox Watchdog <onboarding@resend.dev>"
        try:
            r = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {clave}"},
                json={"from": remitente, "to": [destino], "subject": titulo, "text": cuerpo},
                timeout=15,
            )
            if r.status_code >= 300:
                log(f"AVISO: Resend respondió HTTP {r.status_code}: {r.text[:200]}")
                return False
            return True
        except requests.RequestException as e:
            log(f"AVISO: no se pudo enviar el correo: {type(e).__name__}")
            return False

    def _ntfy(self, titulo: str, cuerpo: str, prioridad: str) -> bool:
        topico = os.environ.get("NTFY_TOPIC")
        if not topico:
            return False
        servidor = os.environ.get("NTFY_SERVER") or "https://ntfy.sh"
        try:
            r = requests.post(
                servidor,
                json={
                    "topic": topico,
                    "title": titulo,
                    "message": cuerpo,
                    "priority": {"default": 3, "high": 4, "urgent": 5}.get(prioridad, 3),
                    "tags": ["electric_plug"],
                },
                timeout=15,
            )
            if r.status_code >= 300:
                log(f"AVISO: ntfy respondió HTTP {r.status_code}.")
                return False
            return True
        except requests.RequestException as e:
            log(f"AVISO: no se pudo enviar a ntfy: {type(e).__name__}")
            return False


# ---------------------------------------------------------------- lectura

def describir(codigo: int | None) -> str:
    if codigo is None:
        return "Sin dato"
    return ESTADOS.get(codigo, f"Código desconocido {codigo}")


def interpretar(status: dict) -> dict:
    """Extrae sólo los campos útiles (el JSON completo trae datos personales)."""
    codigo = status.get("status_id")
    try:
        codigo = int(codigo) if codigo is not None else None
    except (TypeError, ValueError):
        codigo = None
    try:
        potencia = float(status.get("charging_power") or 0)
    except (TypeError, ValueError):
        potencia = 0.0
    config = status.get("config_data") or {}
    errores = {
        k: v for k, v in status.items()
        if "error" in k.lower() and isinstance(v, (int, float, str, bool)) and v not in ("", None)
    }
    return {
        "codigo": codigo,
        "descripcion": describir(codigo),
        "descripcion_api": str(status.get("status_description") or ""),
        "potencia_kw": potencia,
        "corriente_a": round(potencia * 1000 / VOLTAJE, 1),
        "corriente_max_a": config.get("max_charging_current"),
        "disponible_a": status.get("max_available_power"),
        "auto_conectado": codigo in CODIGOS_AUTO_CONECTADO,
        "errores": errores,
    }


def sin_cargar(info: dict) -> bool:
    if not info["auto_conectado"]:
        return False
    if info["codigo"] in CODIGOS_SIN_CARGAR:
        return True
    return info["codigo"] in CODIGOS_CARGANDO and info["potencia_kw"] < POTENCIA_MINIMA_KW


def texto_estado(info: dict) -> str:
    return f"{info['descripcion']} (código {info['codigo']})"


# ---------------------------------------------------------------- principal

def listar_cargadores() -> int:
    """Uso local: imprime los ID de cargador de la cuenta."""
    from wallbox import Wallbox
    w = Wallbox(os.environ["WALLBOX_USER"], os.environ["WALLBOX_PASSWORD"], requestGetTimeout=20)
    w.authenticate()
    for cid in w.getChargersList():
        print(cid)
    return 0


def revisar_conexion(estado: dict, info: dict, alertas: Alertas, t: datetime) -> None:
    """Avisa si el cargador lleva más de MINUTOS_SIN_CONEXION sin conexión, y cuando vuelve."""
    desde = estado.get("sin_conexion_desde")
    if info["codigo"] in CODIGOS_SIN_CONEXION:
        if not desde:
            estado["sin_conexion_desde"] = iso(t)
            log("Cargador sin conexión con la nube de Wallbox.")
            return
        minutos = int((t - parse_t(desde)).total_seconds() // 60)
        log(f"Cargador sin conexión desde las {hora_chile(parse_t(desde))} ({minutos} min).")
        if minutos >= MINUTOS_SIN_CONEXION:
            estado["aviso_sin_conexion"] = True
            alertas.enviar(
                "sin-conexion",
                "Wallbox: cargador sin conexión",
                f"El cargador está sin conexión con la nube de Wallbox desde las "
                f"{hora_chile(parse_t(desde))} ({minutos} min).\n"
                "Mientras tanto el watchdog no puede ver ni reiniciar el cargador. "
                "Revisa el WiFi de la casa o el automático del cargador.",
                prioridad="high",
            )
        return

    if desde:
        if estado.get("aviso_sin_conexion"):
            log(f"El cargador volvió a conectarse (sin conexión desde las {hora_chile(parse_t(desde))}).")
            alertas.enviar(
                f"conexion-{desde}",
                "Wallbox: el cargador volvió a conectarse",
                f"El cargador estuvo sin conexión desde las {hora_chile(parse_t(desde))} "
                f"hasta las {hora_chile(t)}.\nEstado actual: {texto_estado(info)}.",
                unica=True,
            )
        estado["sin_conexion_desde"] = None
        estado["aviso_sin_conexion"] = False


def verificar_reinicio(estado: dict, info: dict, alertas: Alertas, t: datetime) -> None:
    pendiente = estado.get("reinicio_por_verificar")
    if not pendiente or t - parse_t(pendiente["t"]) < timedelta(minutes=5):
        return
    hora = hora_chile(parse_t(pendiente["t"]))
    cargando = info["codigo"] in CODIGOS_CARGANDO and info["potencia_kw"] >= POTENCIA_MINIMA_KW
    original = f"Problema original: {pendiente['motivo']} (código {pendiente['codigo']}).\n"

    if info["codigo"] in CODIGOS_SIN_CONEXION:
        # Tras un reinicio el cargador puede tardar en volver a la nube: se espera hasta 1 h.
        if t - parse_t(pendiente["t"]) < timedelta(minutes=MINUTOS_SIN_CONEXION):
            log(f"Verificación pendiente: el cargador aún no vuelve a conectarse tras el reinicio de las {hora}.")
            return
        estado["reinicio_por_verificar"] = None
        log(f"Verificación: no se puede confirmar el reinicio de las {hora}; el cargador sigue sin conexión.")
        alertas.enviar(
            f"verificacion-{pendiente['t']}",
            "Wallbox: el cargador no volvió a conectarse",
            f"Después del reinicio de las {hora} el cargador no volvió a conectarse a internet.\n"
            + original + "Revisa el WiFi del cargador o corta y repone el automático.",
            prioridad="high", unica=True,
        )
        # Esta alerta ya cubre la de "sin conexión": se evita repetirla de inmediato.
        estado["aviso_sin_conexion"] = True
        estado["ultimas_alertas"]["sin-conexion"] = iso(t)
        return

    estado["reinicio_por_verificar"] = None
    if not cargando and info["auto_conectado"] and info["codigo"] not in CODIGOS_ERROR \
            and not sin_cargar(info):
        # Ya no está pegado, pero tampoco carga (pausa, batería llena, programada, en cola...).
        log(f"Verificación: tras el reinicio de las {hora} el auto no está cargando "
            f"({texto_estado(info)}).")
        alertas.enviar(
            f"verificacion-{pendiente['t']}",
            "Wallbox: el auto sigue sin cargar",
            f"Después del reinicio de las {hora} el cargador ya no está pegado, pero el auto "
            f"no está cargando.\n" + original
            + f"Estado actual: {texto_estado(info)}, {info['potencia_kw']:.1f} kW.\n"
            "Puede ser normal (batería llena, carga programada o pausada desde la app o el auto).",
            unica=True,
        )
        return

    if info["codigo"] in CODIGOS_ERROR or sin_cargar(info):
        log(f"Verificación: el reinicio de las {hora} NO resolvió el problema.")
        alertas.enviar(
            f"verificacion-{pendiente['t']}",
            "Wallbox: el problema sigue" if DRY_RUN else "Wallbox: el reinicio no funcionó",
            f"El reinicio de las {hora} no resolvió el problema.\n"
            f"Problema original: {pendiente['motivo']} (código {pendiente['codigo']}).\n"
            f"Estado actual: {texto_estado(info)}.",
            prioridad="high", unica=True,
        )
    else:
        resultado = "funcionó" if cargando else "parece haber funcionado (el auto ya no está conectado)"
        log(f"Verificación: el reinicio de las {hora} {resultado}.")
        alertas.enviar(
            f"verificacion-{pendiente['t']}",
            "Wallbox: el problema se resolvió solo" if DRY_RUN else "Wallbox: el reinicio funcionó",
            f"El reinicio de las {hora} {resultado}.\n"
            f"Problema original: {pendiente['motivo']} (código {pendiente['codigo']}).\n"
            f"Estado actual: {texto_estado(info)}, {info['potencia_kw']:.1f} kW.",
            unica=True,
        )


def probar_alertas() -> int:
    """Envía una alerta de prueba por correo y ntfy, sin tocar el cargador ni state.json."""
    t = ahora_utc()
    alertas = Alertas({"ultimas_alertas": {}}, t)
    ok_correo = alertas._correo(
        "[PRUEBA] Wallbox Watchdog: alerta de prueba",
        f"Si llegó este correo, Resend funciona.\n\nHora: {hora_chile(t)} (Chile)",
    )
    ok_ntfy = alertas._ntfy(
        "[PRUEBA] Wallbox Watchdog: alerta de prueba",
        f"Si llegó esta notificación, ntfy funciona.\nHora: {hora_chile(t)} (Chile)",
        "default",
    )
    log(f"Prueba de alertas: correo={'ok' if ok_correo else 'FALLÓ'}, ntfy={'ok' if ok_ntfy else 'FALLÓ'}.")
    resumen_github(f"Prueba de alertas: correo={'ok' if ok_correo else 'FALLÓ'}, "
                   f"ntfy={'ok' if ok_ntfy else 'FALLÓ'}")
    return 0 if ok_correo and ok_ntfy else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--listar" in sys.argv:
        return listar_cargadores()
    if "--probar-alertas" in sys.argv:
        return probar_alertas()

    for var in ("WALLBOX_USER", "WALLBOX_PASSWORD", "WALLBOX_CHARGER_ID"):
        if not os.environ.get(var):
            log(f"ERROR: falta la variable {var}.")
            return 1

    from wallbox import Wallbox

    t = ahora_utc()
    estado = cargar_estado()
    alertas = Alertas(estado, t)
    log(f"Watchdog Wallbox. Modo: {'PRUEBA (DRY_RUN)' if DRY_RUN else 'REAL'}.")

    try:
        codigo_salida = revisar(Wallbox, estado, alertas, t)
    finally:
        guardar_estado(estado, t)
    return codigo_salida


def revisar(Wallbox, estado: dict, alertas: Alertas, t: datetime) -> int:
    cid = os.environ["WALLBOX_CHARGER_ID"]
    cliente = Wallbox(os.environ["WALLBOX_USER"], os.environ["WALLBOX_PASSWORD"], requestGetTimeout=20)

    # 1. Login.
    try:
        cliente.authenticate()
    except Exception as e:  # noqa: BLE001 - cualquier falla de login cuenta
        estado["fallos_login"] += 1
        codigo_http = getattr(getattr(e, "response", None), "status_code", None)
        log(f"ERROR de login ({type(e).__name__}, HTTP {codigo_http}). "
            f"Fallos seguidos: {estado['fallos_login']}.")
        if estado["fallos_login"] >= FALLOS_LOGIN_ALERTA:
            alertas.enviar(
                "login",
                "Wallbox: no se puede iniciar sesión",
                f"El watchdog lleva {estado['fallos_login']} intentos seguidos sin poder iniciar "
                f"sesión en Wallbox (último error: HTTP {codigo_http}).\n"
                "Mientras tanto NO está vigilando el cargador. Revisa usuario y contraseña "
                "en los secretos del repositorio.",
                prioridad="high",
            )
            return 1
        return 0
    estado["fallos_login"] = 0

    # 2. Estado del cargador.
    try:
        info = interpretar(cliente.getChargerStatus(cid))
    except Exception as e:  # noqa: BLE001
        estado["fallos_lectura"] += 1
        codigo_http = getattr(getattr(e, "response", None), "status_code", None)
        log(f"ERROR al leer el estado ({type(e).__name__}, HTTP {codigo_http}). "
            f"Fallos seguidos: {estado['fallos_lectura']}.")
        if estado["fallos_lectura"] >= FALLOS_LOGIN_ALERTA:
            alertas.enviar(
                "lectura",
                "Wallbox: no se puede leer el cargador",
                f"Inicio sesión bien, pero lleva {estado['fallos_lectura']} intentos seguidos sin "
                f"poder leer el estado del cargador (HTTP {codigo_http}). Revisa WALLBOX_CHARGER_ID.",
                prioridad="high",
            )
            return 1
        return 0
    estado["fallos_lectura"] = 0

    log(f"Estado: {texto_estado(info)}"
        + (f" | API: '{info['descripcion_api']}'" if info["descripcion_api"] else ""))
    log(f"Potencia: {info['potencia_kw']:.2f} kW (~{info['corriente_a']} A) | "
        f"corriente máx.: {info['corriente_max_a']} A | disponible (power sharing): "
        f"{info['disponible_a']} A | auto conectado: {'sí' if info['auto_conectado'] else 'no'}")
    if info["errores"]:
        log(f"Campos de error informados por la API: {info['errores']}")
    if info["codigo"] is not None and info["codigo"] not in ESTADOS:
        log("AVISO: código de estado desconocido; no se toma ninguna acción.")
    resumen_github(f"**{hora_chile(t)}** · {texto_estado(info)} · {info['potencia_kw']:.2f} kW · "
                   f"auto {'conectado' if info['auto_conectado'] else 'no conectado'}")
    estado["ultimo_codigo"] = info["codigo"]

    # 3. ¿Está conectado a internet? ¿Funcionó el reinicio anterior?
    revisar_conexion(estado, info, alertas, t)
    verificar_reinicio(estado, info, alertas, t)

    # 4. ¿Hay que reiniciar?
    motivo = None
    if info["codigo"] in CODIGOS_ERROR:
        estado["revisiones_sin_cargar"] = 0
        motivo = "cargador en estado de error"
    elif sin_cargar(info):
        estado["revisiones_sin_cargar"] += 1
        n = estado["revisiones_sin_cargar"]
        log(f"Auto conectado y sin cargar: revisión {n} de {REVISIONES_SIN_CARGAR}.")
        if n >= REVISIONES_SIN_CARGAR:
            motivo = "auto conectado pero la carga no parte"
    else:
        estado["revisiones_sin_cargar"] = 0

    if not motivo:
        estado["en_incidente"] = False
        log("Decisión: no hace falta reiniciar.")
        return 0

    # Nuevo incidente (cuenta para la alerta de problemas repetidos).
    if not estado["en_incidente"]:
        estado["en_incidente"] = True
        estado["incidentes"].append({"t": iso(t), "codigo": info["codigo"], "motivo": motivo,
                                     "prueba": DRY_RUN})
    n_incidentes = len(incidentes_en(estado, t, 24))
    repetido = max(n_incidentes, len(reinicios_en(estado, t, 24)) + 1) >= 2

    # 5. Protección anti-bucle.
    if len(reinicios_en(estado, t, 24)) >= MAX_REINICIOS_DIA:
        log(f"LÍMITE: ya hubo {MAX_REINICIOS_DIA} reinicios en 24 h. No se reinicia más.")
        alertas.enviar(
            "limite",
            "Wallbox: límite de reinicios alcanzado",
            f"Problema: {motivo}. Estado: {texto_estado(info)}.\n"
            f"Ya se reinició {MAX_REINICIOS_DIA} veces en 24 horas, así que el watchdog dejó de "
            "reiniciar para no entrar en un bucle. Revisa el cargador en persona "
            "(si es error 102 o se repite, corta y repone el automático).",
            prioridad="urgent",
        )
        return 1
    if len(reinicios_en(estado, t, 1)) >= MAX_REINICIOS_HORA:
        log("Ya hubo un reinicio en la última hora: se espera a la próxima revisión.")
        return 0

    # 6. Reiniciar (o simularlo).
    if DRY_RUN:
        log(f"[PRUEBA] Se reiniciaría el cargador. Motivo: {motivo}.")
        ok, detalle = True, "simulado (DRY_RUN)"
    else:
        log(f"Reiniciando el cargador. Motivo: {motivo}.")
        try:
            cliente.restartCharger(cid)
            ok, detalle = True, "Wallbox aceptó la orden de reinicio"
        except Exception as e:  # noqa: BLE001
            codigo_http = getattr(getattr(e, "response", None), "status_code", None)
            ok, detalle = False, f"Wallbox rechazó la orden ({type(e).__name__}, HTTP {codigo_http})"
        log(f"Resultado: {detalle}.")

    estado["reinicios"].append({"t": iso(t), "codigo": info["codigo"], "motivo": motivo,
                                "prueba": DRY_RUN, "ok": ok})
    estado["revisiones_sin_cargar"] = 0
    if ok:
        estado["reinicio_por_verificar"] = {"t": iso(t), "codigo": info["codigo"], "motivo": motivo}

    n_reinicios = len(reinicios_en(estado, t, 24))
    cuerpo = (
        f"Qué pasó: {motivo}.\n"
        f"Estado: {texto_estado(info)}"
        + (f" | API: {info['descripcion_api']}" if info["descripcion_api"] else "")
        + (f"\nCampos de error: {info['errores']}" if info["errores"] else "")
        + f"\nReinicio: {detalle}."
        + ("\nSe confirmará si funcionó en la próxima revisión (unos 15 minutos)." if ok else "")
        + f"\nReinicios en 24 h: {n_reinicios} de {MAX_REINICIOS_DIA}. Incidentes en 24 h: {n_incidentes}."
    )
    if DRY_RUN:
        titulo = "Wallbox: se reiniciaría el cargador" + (" (falla repetida)" if repetido else "")
    elif repetido:
        titulo = "Wallbox: falla repetida, cargador reiniciado"
    else:
        titulo = "Wallbox: cargador reiniciado" if ok else "Wallbox: no se pudo reiniciar"
    alertas.enviar(f"reinicio-{iso(t)}", titulo, cuerpo,
                   prioridad="high" if (repetido or not ok) else "default", unica=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
