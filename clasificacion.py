"""
clasificacion.py — Motor de reglas configurable para clasificar una receta como
SENCILLA (cola Medicamentos Express / Call Center) o COMPLEJA (cola Entrega de
medicamentos en Webchat).

Principios:
- Fallo seguro: solo es CALL_CENTER si TODAS las reglas automaticas activas dan
  CUMPLE. Cualquier dato ilegible (INDETERMINADO) o error (ERROR) -> WEBCHAT.
- Las reglas viven en la tabla clasificacion_reglas (base recetas) y se prenden
  o apagan sin desplegar. Cache en memoria de 60 s por instancia.
- Reglas MANUALES (SITEDS, tipo de plan: se revisan en Splora) no se calculan:
  salen como PENDIENTE_MANUAL para que la asesora de Express las confirme.
- Modo SOMBRA: calcula y registra, pero canal_destino siempre es WEBCHAT.

Funciones publicas:
- normalizar_medicamentos(analisis, hoy): completa la duracion de cada
  medicamento (dias, fuente, uso continuo) y recalcula receta_extendida.
- receta_vencida(analisis, hoy, max_dias): True/False/None.
- clasificar(analisis, ...): devuelve el bloque "clasificacion" del contrato.
"""

import hashlib
import json
import math
import re
import time
import uuid
import unicodedata
from datetime import date, datetime, timezone, timedelta

LIMA_TZ = timezone(timedelta(hours=-5))
VERSION_CONTRATO = "1.0"
TTL_CACHE_SEG = 60

CUMPLE = "CUMPLE"
NO_CUMPLE = "NO_CUMPLE"
INDETERMINADO = "INDETERMINADO"
ERROR = "ERROR"
DESACTIVADA = "DESACTIVADA"
PENDIENTE_MANUAL = "PENDIENTE_MANUAL"

CANAL_CALL_CENTER = "CALL_CENTER"
CANAL_WEBCHAT = "WEBCHAT"

CONFIG_DEFECTO = {
    "motor_activo": True,
    "modo": "SOMBRA",
    "porcentaje_activacion": 0,
    "campana_call_center": "medicamentos_express",
}

_cache = {"t": 0.0, "config": None, "reglas": None, "version": None}


# ──────────────────────────────────────────────────────────────
# Utilidades de texto y numeros
# ──────────────────────────────────────────────────────────────
def _sin_tildes(texto) -> str:
    texto = unicodedata.normalize("NFD", str(texto or ""))
    return "".join(c for c in texto if unicodedata.category(c) != "Mn").upper().strip()


def _numero(valor):
    """Convierte a float positivo o devuelve None (acepta '1', '1.5', '1,5', 2)."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor) if valor > 0 else None
    m = re.search(r"\d+(?:[.,]\d+)?", str(valor))
    if not m:
        return None
    try:
        n = float(m.group(0).replace(",", "."))
    except ValueError:
        return None
    return n if n > 0 else None


def _entero(valor):
    n = _numero(valor)
    return int(round(n)) if n is not None else None


def _booleano(valor) -> bool:
    if isinstance(valor, bool):
        return valor
    return _sin_tildes(valor) in ("TRUE", "S", "SI", "1", "YES")


def _json(valor, defecto):
    """pg8000 devuelve JSONB ya decodificado; por si acaso acepta texto."""
    if valor is None:
        return defecto
    if isinstance(valor, (dict, list, bool, int, float)):
        return valor
    try:
        return json.loads(valor)
    except (TypeError, ValueError):
        return valor


# ──────────────────────────────────────────────────────────────
# Duracion del tratamiento
# ──────────────────────────────────────────────────────────────
_PALABRAS_NUMERO = {
    "UN": 1, "UNO": 1, "UNA": 1, "DOS": 2, "TRES": 3, "CUATRO": 4, "CINCO": 5,
    "SEIS": 6, "SIETE": 7, "OCHO": 8, "NUEVE": 9, "DIEZ": 10, "ONCE": 11,
    "DOCE": 12, "TRECE": 13, "CATORCE": 14, "QUINCE": 15, "VEINTE": 20,
    "VEINTIUN": 21, "VEINTIUNO": 21, "TREINTA": 30, "SESENTA": 60, "NOVENTA": 90,
}
_UNIDADES_DIAS = (
    (r"D|DS|DIA|DIAS", 1),
    (r"SEM|SEMS|SEMANA|SEMANAS", 7),
    (r"MES|MESES", 30),
    (r"ANO|ANOS", 365),
)
_RE_CONTINUO = re.compile(
    r"CONTINU|PERMANENT|INDEFINID|CRONIC|DE POR VIDA|DE FORMA PERMANENTE|HASTA NUEVO AVISO|SIN SUSPENDER"
)
_RE_CONDICIONAL = re.compile(r"\bSOS\b|\bPRN\b|EN CASO DE|SI HAY|SI PRESENTA|CONDICIONAL")


def parsear_duracion_texto(texto):
    """Lee la duracion escrita en la receta. Devuelve:
    - ("CONTINUO", None) si indica uso continuo/permanente
    - ("DIAS", n) si encuentra una cantidad con unidad
    - (None, None) si no se puede leer con certeza
    """
    t = _sin_tildes(texto)
    if not t:
        return None, None
    if _RE_CONTINUO.search(t):
        return "CONTINUO", None
    for palabra, valor in _PALABRAS_NUMERO.items():
        t = re.sub(rf"\b{palabra}\b", str(valor), t)
    encontrados = []
    for patron, factor in _UNIDADES_DIAS:
        for m in re.finditer(rf"(\d+(?:[.,]\d+)?)\s*(?:{patron})\b", t):
            try:
                encontrados.append(math.ceil(float(m.group(1).replace(",", ".")) * factor))
            except ValueError:
                continue
    if not encontrados:
        return None, None
    # Si hay varias cifras (p. ej. "7 DIAS, LUEGO 1 MES") se toma la mayor: es la estimacion segura.
    return "DIAS", max(encontrados)


def tomas_por_dia_de_frecuencia(texto):
    """Respaldo cuando Gemini no devolvio tomas_por_dia."""
    t = _sin_tildes(texto)
    if not t:
        return None
    m = re.search(r"(?:C/|CADA)\s*(\d+)\s*(?:H|HR|HRS|HORA|HORAS)\b", t)
    if m:
        horas = int(m.group(1))
        return 24 / horas if 0 < horas <= 24 else None
    m = re.search(r"(\d+)\s*VECES\s*(?:AL|POR|X)\s*DIA", t)
    if m:
        return float(m.group(1))
    if re.search(r"VEZ\s*(?:AL|POR|X)\s*DIA|DIARI|CADA DIA|C/24|NOCHE|MANANA|ANTES DE DORMIR", t):
        return 1.0
    return None


def normalizar_medicamentos(analisis: dict, hoy: date = None) -> None:
    """Completa, en cada medicamento, los campos que usa la regla NO_RECETA_EXTENDIDA:
    duracion_texto, duracion_dias (final), duracion_fuente, uso_continuo, uso_condicional,
    duracion_conflicto. Recalcula receta_extendida (S/N) cuando la duracion es conocida.
    Nunca lanza excepcion."""
    for med in analisis.get("medicamentos") or []:
        if not isinstance(med, dict):
            continue
        try:
            _normalizar_un_medicamento(med)
        except Exception as e:  # noqa: BLE001 — un medicamento raro no debe tumbar la receta
            print(f"[WARN] normalizar_medicamentos: {e}")
            med["duracion_fuente"] = "NO_INDICADA"
            med["duracion_dias"] = None


def _normalizar_un_medicamento(med: dict) -> None:
    texto = str(med.get("duracion_texto") or med.get("duracion") or "").strip()
    med["duracion_texto"] = texto
    tipo, dias_texto = parsear_duracion_texto(texto)
    dias_ia = _entero(med.get("duracion_dias"))

    uso_continuo = _booleano(med.get("uso_continuo")) or tipo == "CONTINUO"
    uso_condicional = _booleano(med.get("uso_condicional")) or bool(
        _RE_CONDICIONAL.search(_sin_tildes(f"{texto} {med.get('frecuencia') or ''}"))
    )
    med["uso_continuo"] = uso_continuo
    med["uso_condicional"] = uso_condicional
    med["duracion_conflicto"] = False

    if uso_continuo:
        med["duracion_dias"] = None
        med["duracion_fuente"] = "CONTINUO"
    elif dias_texto is not None:
        # La IA y el texto deben coincidir (tolerancia de 1 dia por redondeos de "1 mes" = 30/31).
        if dias_ia is not None and abs(dias_ia - dias_texto) > 1:
            med["duracion_conflicto"] = True
        med["duracion_dias"] = dias_texto
        med["duracion_fuente"] = "EXPLICITA"
    else:
        # Sin duracion legible en el texto: no se confia en un numero de la IA sin respaldo escrito.
        dias_inferidos = _inferir_por_cantidad(med)
        if dias_inferidos is not None:
            med["duracion_dias"] = dias_inferidos
            med["duracion_fuente"] = "INFERIDA_CANTIDAD"
        else:
            med["duracion_dias"] = None
            med["duracion_fuente"] = "NO_INDICADA"

    if uso_continuo or (med["duracion_dias"] or 0) > 30:
        med["receta_extendida"] = "S"
    elif med["duracion_dias"] is not None:
        med["receta_extendida"] = "N"
    # si no hay duracion se conserva lo que haya dicho Gemini (compatibilidad)


def _inferir_por_cantidad(med: dict):
    cantidad = _numero(med.get("cantidad_total"))
    dosis = _numero(med.get("dosis_por_toma"))
    tomas = _numero(med.get("tomas_por_dia")) or tomas_por_dia_de_frecuencia(med.get("frecuencia"))
    if not (cantidad and dosis and tomas):
        return None
    return int(math.ceil(cantidad / (dosis * tomas)))


def _parsear_fecha(valor):
    if not valor:
        return None
    try:
        return datetime.strptime(str(valor).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def receta_vencida(analisis: dict, hoy: date, max_dias: int = 30):
    """True si la fecha de emision tiene mas de max_dias; None si no se puede saber."""
    fecha = _parsear_fecha(analisis.get("fecha_emision"))
    if fecha is None or fecha > hoy + timedelta(days=1):
        return None
    return (hoy - fecha).days > max_dias


# ──────────────────────────────────────────────────────────────
# Configuracion (tablas clasificacion_config / clasificacion_reglas)
# ──────────────────────────────────────────────────────────────
def cargar_configuracion(abrir_conexion, forzar: bool = False):
    """(config, reglas, version). Usa cache de 60 s. Si la base falla y hay cache, usa la cache;
    si no hay cache, relanza la excepcion (el motor responde WEBCHAT)."""
    ahora = time.time()
    if not forzar and _cache["config"] is not None and ahora - _cache["t"] < TTL_CACHE_SEG:
        return _cache["config"], _cache["reglas"], _cache["version"]
    try:
        conn, connector = abrir_conexion()
        try:
            cur = conn.cursor()
            cur.execute("SELECT clave, valor, actualizado_en FROM clasificacion_config")
            filas_config = cur.fetchall()
            cur.execute("""
                SELECT codigo, nombre, activa, verificacion, parametros, orden, actualizado_en
                FROM clasificacion_reglas ORDER BY orden, codigo
            """)
            filas_reglas = cur.fetchall()
            cur.close()
        finally:
            conn.close()
            connector.close()
    except Exception:
        if _cache["config"] is not None:
            print("[WARN] clasificacion: no se pudo leer la configuracion, se usa la cache anterior")
            return _cache["config"], _cache["reglas"], _cache["version"]
        raise

    config = dict(CONFIG_DEFECTO)
    fechas = []
    for clave, valor, actualizado in filas_config:
        config[clave] = _json(valor, valor)
        if actualizado:
            fechas.append(actualizado)
    reglas = []
    for codigo, nombre, activa, verificacion, parametros, orden, actualizado in filas_reglas:
        reglas.append({
            "codigo": codigo,
            "nombre": nombre,
            "activa": bool(activa),
            "verificacion": (verificacion or "AUTOMATICA").upper(),
            "parametros": _json(parametros, {}) or {},
            "orden": orden,
        })
        if actualizado:
            fechas.append(actualizado)
    version = max(fechas).isoformat() if fechas else None

    _cache.update({"t": ahora, "config": config, "reglas": reglas, "version": version})
    return config, reglas, version


# ──────────────────────────────────────────────────────────────
# Reglas automaticas: cada una devuelve (estado, detalle, evidencia)
# ──────────────────────────────────────────────────────────────
def _regla_lectura_confiable(ctx, p):
    a = ctx["analisis"]
    umbral = _numero(p.get("umbral_ocr")) or 0.87
    conf = a.get("confianza_ocr")
    if a.get("tiene_manuscrito"):
        return NO_CUMPLE, "Texto manuscrito o confianza OCR baja", {"confianza_ocr": conf}
    if conf is None:
        return INDETERMINADO, "Sin confianza OCR", {}
    if conf < umbral:
        return NO_CUMPLE, f"OCR {conf} menor a {umbral}", {"confianza_ocr": conf}
    errores = (ctx.get("info_multi") or {}).get("errores") or []
    if errores:
        return INDETERMINADO, f"{len(errores)} imagen(es) sin procesar", {"errores": errores}
    if not a.get("medicamentos"):
        return INDETERMINADO, "No se leyo ningun medicamento", {}
    return CUMPLE, f"OCR {conf}", {"confianza_ocr": conf}


def _regla_revision_ia(ctx, p):
    a = ctx["analisis"]
    if not a.get("requiere_revision_ia"):
        return CUMPLE, "", {}
    motivo = _sin_tildes(a.get("motivo_revision_ia"))
    ignorados = [_sin_tildes(m) for m in (p.get("motivos_ignorados") or []) if m]
    ignorados.append("RECETA VENCIDA")   # la vigencia la evalua RECETA_VIGENTE
    if motivo and any(i and i in motivo for i in ignorados):
        return CUMPLE, f"Observacion ignorada: {motivo}", {"motivo": motivo}
    return NO_CUMPLE, motivo or "La IA marco la receta para revision", {"motivo": motivo}


def _regla_receta_vigente(ctx, p):
    a = ctx["analisis"]
    max_dias = _entero(p.get("max_dias")) or 30
    fecha = _parsear_fecha(a.get("fecha_emision"))
    if fecha is None:
        return INDETERMINADO, "Fecha de emision ilegible", {"fecha_emision": a.get("fecha_emision")}
    hoy = ctx["hoy"]
    if fecha > hoy + timedelta(days=1):
        return INDETERMINADO, f"Fecha de emision futura ({fecha})", {"fecha_emision": str(fecha)}
    dias = (hoy - fecha).days
    ev = {"fecha_emision": str(fecha), "dias": dias}
    if dias > max_dias:
        return NO_CUMPLE, f"Emitida hace {dias} dias (maximo {max_dias})", ev
    return CUMPLE, f"Emitida {fecha}, hace {dias} dias", ev


def _detalles_petitorio(ctx):
    """Lista (medicamento, detalle) o None si algun medicamento no tiene la busqueda en petitorio."""
    meds = ctx["analisis"].get("medicamentos") or []
    if not meds:
        return None
    pares = []
    for m in meds:
        detalle = m.get("petitorio_detalle")
        if not isinstance(detalle, list) or not detalle:
            return None
        pares.append((m, detalle))
    return pares


def _regla_petitorio(ctx, p):
    pares = _detalles_petitorio(ctx)
    if pares is None:
        return INDETERMINADO, "Medicamento sin principio activo identificable", {}
    aceptar_difuso = _booleano(p.get("aceptar_match_difuso"))
    fuera, difusos, total = [], [], 0
    for m, detalle in pares:
        for d in detalle:
            total += 1
            if not d.get("en_petitorio"):
                fuera.append(d.get("componente") or m.get("nombre"))
            elif d.get("match_difuso") and not aceptar_difuso:
                difusos.append(d.get("componente") or m.get("nombre"))
    if fuera:
        return NO_CUMPLE, "Fuera de petitorio: " + ", ".join(fuera), {"fuera": fuera}
    if difusos:
        return INDETERMINADO, "Coincidencia aproximada: " + ", ".join(difusos), {"aproximados": difusos}
    return CUMPLE, f"{total} de {total} componentes", {}


def _regla_bandera_petitorio(ctx, clave, texto):
    pares = _detalles_petitorio(ctx)
    if pares is None:
        return INDETERMINADO, "Medicamento sin principio activo identificable", {}
    con_bandera = [d.get("componente") or m.get("nombre") for m, det in pares for d in det if d.get(clave)]
    if con_bandera:
        return NO_CUMPLE, f"{texto}: " + ", ".join(con_bandera), {"medicamentos": con_bandera}
    return CUMPLE, "", {}


def _regla_sin_carta(ctx, p):
    return _regla_bandera_petitorio(ctx, "requiere_carta_garantia", "Requiere carta de garantia")


def _regla_sin_cuida(ctx, p):
    return _regla_bandera_petitorio(ctx, "requiere_cuida", "Requiere farmacia CUIDA")


def _regla_sin_autorizacion(ctx, p):
    return _regla_bandera_petitorio(ctx, "con_autorizacion", "Requiere autorizacion (Con Aut)")


def _regla_no_extendida(ctx, p):
    a = ctx["analisis"]
    max_dias = _entero(p.get("max_dias")) or 30
    inferir = _booleano(p.get("inferir_por_cantidad", True))
    meds = a.get("medicamentos") or []
    if not meds:
        return INDETERMINADO, "No se leyo ningun medicamento", {}
    evidencia, largos, dudosos = [], [], []
    for m in meds:
        fuente = m.get("duracion_fuente") or "NO_INDICADA"
        dias = m.get("duracion_dias")
        evidencia.append({
            "nombre": m.get("nombre"), "duracion_texto": m.get("duracion_texto") or "",
            "duracion_dias": dias, "fuente": fuente, "uso_continuo": bool(m.get("uso_continuo")),
        })
        nombre = m.get("nombre") or m.get("principio_activo") or "?"
        if m.get("uso_continuo"):
            largos.append(f"{nombre} uso continuo")
        elif m.get("duracion_conflicto"):
            dudosos.append(f"{nombre} duracion contradictoria")
        elif fuente == "INFERIDA_CANTIDAD" and not inferir:
            dudosos.append(f"{nombre} sin duracion escrita")
        elif dias is None:
            dudosos.append(f"{nombre} sin duracion legible")
        elif dias > max_dias:
            largos.append(f"{nombre} {dias} dias")
    ev = {"medicamentos": evidencia}
    indicacion = (a.get("indicacion_extendida") or "").strip()
    if indicacion:
        ev["indicacion_extendida"] = indicacion
        largos.append(f"Indicacion: {indicacion}")
    if largos:
        return NO_CUMPLE, "; ".join(largos), ev
    if dudosos:
        return INDETERMINADO, "; ".join(dudosos), ev
    maximo = max((e["duracion_dias"] or 0) for e in evidencia)
    return CUMPLE, f"Maximo {maximo} dias", ev


def _regla_dni_coincide(ctx, p):
    dni_receta = re.sub(r"\D", "", str(ctx["analisis"].get("dni_paciente") or ""))
    doi = re.sub(r"\D", "", str(ctx.get("doi") or ""))
    if not doi:
        return INDETERMINADO, "El chat no envio DOI", {}
    if not dni_receta:
        estado = str(p.get("si_receta_sin_dni") or INDETERMINADO).upper()
        estado = estado if estado in (CUMPLE, NO_CUMPLE, INDETERMINADO) else INDETERMINADO
        return estado, "La receta no muestra DNI", {}
    if dni_receta == doi:
        return CUMPLE, "", {}
    return NO_CUMPLE, "El DNI de la receta no coincide con el del chat", {"dni_receta": dni_receta}


# ── Reglas por especialidad, diagnostico y clinica ─────────────
def _codigo_cie10(codigo) -> str:
    """'F32.9' -> 'F329'; 'n 52' -> 'N52'. Solo letras y digitos, en mayusculas."""
    return re.sub(r"[^A-Z0-9]", "", _sin_tildes(codigo))


def _diagnosticos(analisis):
    return [d for d in (analisis.get("diagnosticos") or []) if isinstance(d, dict)
            and (str(d.get("codigo") or "").strip() or str(d.get("descripcion") or "").strip())]


def _lista(p, clave):
    return [_sin_tildes(x) for x in (p.get(clave) or []) if str(x or "").strip()]


def _estado_sin_dato(p, clave="si_no_se_lee"):
    estado = str(p.get(clave) or INDETERMINADO).upper()
    return estado if estado in (CUMPLE, NO_CUMPLE, INDETERMINADO) else INDETERMINADO


def _regla_especialidad(ctx, p, nombre_area):
    """Comun a SIN_PSIQUIATRIA y SIN_ONCOLOGIA. NO_CUMPLE si la especialidad del medico (o su nombre/sello)
    contiene una palabra de la lista, o si algun diagnostico CIE-10 empieza con un prefijo de la lista.
    Si la receta no muestra la especialidad y ningun diagnostico la delata: estado de 'si_no_se_lee'."""
    a = ctx["analisis"]
    especialidad = _sin_tildes(a.get("especialidad_medico"))
    texto_medico = f"{especialidad} {_sin_tildes(a.get('nombre_medico'))}"
    palabras = _lista(p, "palabras_especialidad")
    hallada = next((w for w in palabras if w and w in texto_medico), None)
    if hallada:
        return NO_CUMPLE, f"Medico de {nombre_area}: {especialidad or _sin_tildes(a.get('nombre_medico'))}", \
            {"especialidad": especialidad}

    clinica = _sin_tildes(a.get("nombre_clinica"))
    palabra_clinica = next((w for w in _lista(p, "palabras_clinica") if w and w in clinica), None)
    if palabra_clinica:
        return NO_CUMPLE, f"Centro de {nombre_area}: {clinica}", {"clinica": clinica}

    prefijos = [_codigo_cie10(x) for x in (p.get("prefijos_cie10") or []) if _codigo_cie10(x)]
    for d in _diagnosticos(a):
        codigo = _codigo_cie10(d.get("codigo"))
        if codigo and any(codigo.startswith(px) for px in prefijos):
            return NO_CUMPLE, f"Diagnostico de {nombre_area}: {d.get('codigo')} {d.get('descripcion') or ''}".strip(), \
                {"codigo": d.get("codigo")}

    if not especialidad:
        return _estado_sin_dato(p), "La receta no muestra la especialidad del medico", {}
    return CUMPLE, f"Especialidad: {especialidad}", {"especialidad": especialidad}


def _regla_sin_psiquiatria(ctx, p):
    return _regla_especialidad(ctx, p, "psiquiatria")


def _regla_sin_oncologia(ctx, p):
    return _regla_especialidad(ctx, p, "oncologia")


def _regla_sin_disfuncion_erectil(ctx, p):
    diagnosticos = _diagnosticos(ctx["analisis"])
    if not diagnosticos:
        return _estado_sin_dato(p, "si_sin_diagnosticos"), "La receta no muestra diagnosticos", {}
    codigos = [_codigo_cie10(x) for x in (p.get("codigos_cie10") or []) if _codigo_cie10(x)]
    palabras = _lista(p, "palabras_diagnostico")
    for d in diagnosticos:
        codigo = _codigo_cie10(d.get("codigo"))
        descripcion = _sin_tildes(d.get("descripcion"))
        if (codigo and any(codigo.startswith(c) for c in codigos)) or any(w and w in descripcion for w in palabras):
            return NO_CUMPLE, f"Diagnostico: {d.get('codigo') or ''} {d.get('descripcion') or ''}".strip(), \
                {"codigo": d.get("codigo")}
    return CUMPLE, "", {}


def _regla_clinica_permitida(ctx, p):
    a = ctx["analisis"]
    clinica = _sin_tildes(a.get("nombre_clinica"))
    ruc = re.sub(r"\D", "", str(a.get("ruc_clinica") or ""))
    excluida = next((c for c in _lista(p, "clinicas") if c and c in clinica), None)
    rucs = [re.sub(r"\D", "", str(x)) for x in (p.get("rucs") or []) if re.sub(r"\D", "", str(x))]
    if excluida or (ruc and ruc in rucs):
        return NO_CUMPLE, f"Clinica excluida: {clinica or ruc}", {"clinica": clinica, "ruc": ruc}
    if not clinica and not ruc:
        return _estado_sin_dato(p), "No se lee la clinica", {}
    return CUMPLE, clinica or f"RUC {ruc}", {"clinica": clinica, "ruc": ruc}


REGLAS_AUTOMATICAS = {
    "LECTURA_CONFIABLE": _regla_lectura_confiable,
    "REVISION_IA": _regla_revision_ia,
    "RECETA_VIGENTE": _regla_receta_vigente,
    "PETITORIO": _regla_petitorio,
    "SIN_CARTA_GARANTIA": _regla_sin_carta,
    "SIN_CUIDA": _regla_sin_cuida,
    "SIN_AUTORIZACION": _regla_sin_autorizacion,
    "NO_RECETA_EXTENDIDA": _regla_no_extendida,
    "DNI_COINCIDE": _regla_dni_coincide,
    "SIN_PSIQUIATRIA": _regla_sin_psiquiatria,
    "SIN_ONCOLOGIA": _regla_sin_oncologia,
    "SIN_DISFUNCION_ERECTIL": _regla_sin_disfuncion_erectil,
    "CLINICA_PERMITIDA": _regla_clinica_permitida,
}

TEXTOS_MANUALES = {
    "SITEDS_VIGENTE": "Atención SITEDS en los últimos {max_dias} días (Splora)",
    "TIPO_PLAN": "Plan {permitidos} (Splora)",
}


def _texto_manual(regla):
    p = regla["parametros"] or {}
    plantilla = TEXTOS_MANUALES.get(regla["codigo"])
    if not plantilla:
        return regla["nombre"]
    permitidos = p.get("permitidos") or []
    return plantilla.format(max_dias=p.get("max_dias", 7),
                            permitidos=" o ".join(str(x) for x in permitidos) if permitidos else "permitido")


# ──────────────────────────────────────────────────────────────
# Clasificacion
# ──────────────────────────────────────────────────────────────
def _en_porcentaje(celular: str, porcentaje) -> bool:
    try:
        pct = max(0, min(100, int(float(porcentaje))))
    except (TypeError, ValueError):
        pct = 0
    if pct >= 100:
        return True
    if pct <= 0:
        return False
    cubeta = int(hashlib.md5(str(celular or "").encode("utf-8")).hexdigest(), 16) % 100
    return cubeta < pct


def _bloque_webchat(motivo, modo="SOMBRA", validaciones=None, version=None, inicio=None, evaluacion_id=None):
    return {
        "version_contrato": VERSION_CONTRATO,
        "evaluacion_id": evaluacion_id or str(uuid.uuid4()),
        "modo": modo,
        "es_caso_sencillo": False,
        "canal_sugerido": CANAL_WEBCHAT,
        "canal_destino": CANAL_WEBCHAT,
        "campana_destino": None,
        "motivo_principal": motivo,
        "motivos": [motivo] if motivo else [],
        "verificaciones_manuales": [],
        "validaciones": validaciones or [],
        "config_version": version,
        "evaluado_en": datetime.now(LIMA_TZ).isoformat(timespec="seconds"),
        "duracion_ms": int((time.time() - inicio) * 1000) if inicio else 0,
    }


def clasificar(analisis: dict, *, doi: str = "", celular: str = "", receta_id=None,
               info_multi: dict = None, abrir_conexion=None, hoy: date = None) -> dict:
    """Evalua las reglas y devuelve el bloque 'clasificacion'. Nunca lanza excepcion.
    Si abrir_conexion viene, lee la configuracion y guarda el resultado en receta_clasificaciones."""
    inicio = time.time()
    hoy = hoy or datetime.now(LIMA_TZ).date()
    try:
        config, reglas, version = cargar_configuracion(abrir_conexion)
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] clasificacion: configuracion no disponible: {e}")
        return _bloque_webchat("CONFIG_NO_DISPONIBLE", inicio=inicio)

    try:
        bloque = _evaluar(analisis, config, reglas, version, doi, celular, info_multi, hoy, inicio)
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] clasificacion: error en el motor: {e}")
        bloque = _bloque_webchat("ERROR_MOTOR", modo=str(config.get("modo") or "SOMBRA").upper(),
                                 version=version, inicio=inicio)

    if abrir_conexion and receta_id:
        _guardar_clasificacion(abrir_conexion, receta_id, bloque, config, reglas)
    return bloque


def _evaluar(analisis, config, reglas, version, doi, celular, info_multi, hoy, inicio):
    modo = str(config.get("modo") or "SOMBRA").upper()
    if not _booleano(config.get("motor_activo", True)):
        return _bloque_webchat("MOTOR_APAGADO", modo=modo, version=version, inicio=inicio)

    ctx = {"analisis": analisis, "doi": doi, "celular": celular, "info_multi": info_multi, "hoy": hoy}
    validaciones, manuales, motivos = [], [], []
    automaticas_activas = 0
    todas_cumplen = True
    motivo_principal = ""

    for regla in reglas:
        codigo = regla["codigo"]
        item = {"codigo": codigo, "nombre": regla["nombre"], "verificacion": regla["verificacion"]}
        if not regla["activa"]:
            item.update({"estado": DESACTIVADA, "detalle": ""})
            validaciones.append(item)
            continue
        if regla["verificacion"] == "MANUAL":
            texto = _texto_manual(regla)
            item.update({"estado": PENDIENTE_MANUAL, "detalle": "Revisar en Splora"})
            manuales.append({"codigo": codigo, "texto": texto})
            validaciones.append(item)
            continue
        funcion = REGLAS_AUTOMATICAS.get(codigo)
        if funcion is None:
            item.update({"estado": DESACTIVADA, "detalle": "Regla sin implementacion en el servicio"})
            validaciones.append(item)
            continue
        automaticas_activas += 1
        try:
            estado, detalle, evidencia = funcion(ctx, regla["parametros"] or {})
        except Exception as e:  # noqa: BLE001
            estado, detalle, evidencia = ERROR, f"Error al evaluar: {e}"[:200], {}
        item.update({"estado": estado, "detalle": detalle})
        if evidencia:
            item["evidencia"] = evidencia
        validaciones.append(item)
        if estado != CUMPLE:
            todas_cumplen = False
            if not motivo_principal:
                motivo_principal = codigo
            motivos.append(f"{codigo}: {detalle}" if detalle else codigo)

    if automaticas_activas == 0:
        todas_cumplen = False
        motivo_principal = motivo_principal or "SIN_REGLAS_ACTIVAS"
        motivos.append("SIN_REGLAS_ACTIVAS")

    canal_sugerido = CANAL_CALL_CENTER if todas_cumplen else CANAL_WEBCHAT
    canal_destino = CANAL_WEBCHAT
    if (canal_sugerido == CANAL_CALL_CENTER and modo == "ACTIVO"
            and _en_porcentaje(celular, config.get("porcentaje_activacion", 0))):
        canal_destino = CANAL_CALL_CENTER

    return {
        "version_contrato": VERSION_CONTRATO,
        "evaluacion_id": str(uuid.uuid4()),
        "modo": modo,
        "es_caso_sencillo": canal_sugerido == CANAL_CALL_CENTER,
        "canal_sugerido": canal_sugerido,
        "canal_destino": canal_destino,
        "campana_destino": config.get("campana_call_center") if canal_destino == CANAL_CALL_CENTER else None,
        "motivo_principal": motivo_principal,
        "motivos": motivos,
        "verificaciones_manuales": manuales if canal_sugerido == CANAL_CALL_CENTER else [],
        "validaciones": validaciones,
        "config_version": version,
        "evaluado_en": datetime.now(LIMA_TZ).isoformat(timespec="seconds"),
        "duracion_ms": int((time.time() - inicio) * 1000),
    }


def _guardar_clasificacion(abrir_conexion, receta_id, bloque, config, reglas):
    """Auditoria en receta_clasificaciones. Un fallo aqui solo se registra en el log."""
    try:
        conn, connector = abrir_conexion()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO receta_clasificaciones (
                    receta_id, evaluacion_id, modo, canal_sugerido, canal_destino,
                    validaciones, config_snapshot, duracion_ms
                ) VALUES (%s, CAST(%s AS UUID), %s, %s, %s, CAST(%s AS JSONB), CAST(%s AS JSONB), %s)
            """, (
                receta_id, bloque["evaluacion_id"], bloque["modo"],
                bloque["canal_sugerido"], bloque["canal_destino"],
                json.dumps(bloque["validaciones"], ensure_ascii=False, default=str),
                json.dumps({"config": config, "reglas": reglas}, ensure_ascii=False, default=str),
                bloque.get("duracion_ms"),
            ))
            conn.commit()
            cur.close()
        finally:
            conn.close()
            connector.close()
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] clasificacion: no se pudo guardar en receta_clasificaciones: {e}")
