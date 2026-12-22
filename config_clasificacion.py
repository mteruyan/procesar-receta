"""
config_clasificacion.py — Página /config-clasificacion?key=...

Ver y cambiar, sin psql ni despliegue, el motor de reglas que clasifica las recetas
(Medicamentos Express vs Entrega de medicamentos):
- Motor: interruptor general, modo (SOMBRA / ACTIVO) y porcentaje de activación.
- Reglas: encender/apagar cada una y editar sus parámetros.
- Filtro de fechas (Hoy, Ayer, Esta semana, Este mes, Personalizado) para el resumen y la lista.
- Resumen del periodo (qué habría ido a Express y por qué fallaron las demás).
- Últimas recetas clasificadas: solo la ruta del archivo en el bucket (para bajarla con gcloud y
  comparar una receta Express con una que no lo fue). La página no lee ni sirve el archivo.
- Historial de cambios.

Protegida con la misma llave que /dashboard-recetas (DASHBOARD_RECETAS_KEY, ?key=...).
Los cambios se aplican en esta instancia al instante y en las demás en menos de 60 s (caché del motor).
"""

import html
import json
import os
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlencode

import clasificacion

LIMA_TZ = timezone(timedelta(hours=-5))
HEADERS_HTML = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}

# Explicación de cada regla para quien opera la página (no afecta la lógica, que vive en clasificacion.py).
DESCRIPCIONES = {
    "LECTURA_CONFIABLE": "La receta se leyó bien: sin manuscrito, confianza OCR sobre el umbral y todas las imágenes procesadas.",
    "REVISION_IA": "Gemini no marcó observaciones (medicamento controlado, sin firma, medicamento no identificable). "
                   "La vigencia no cuenta aquí: la evalúa Receta vigente.",
    "RECETA_VIGENTE": "La fecha de emisión tiene como máximo N días (se calcula con la fecha de hoy).",
    "PETITORIO": "Todos los principios activos están en el petitorio. Por defecto, una coincidencia aproximada no cuenta como cumple.",
    "SIN_CARTA_GARANTIA": "Ningún medicamento requiere carta de garantía.",
    "SIN_CUIDA": "Ningún medicamento requiere farmacia CUIDA.",
    "SIN_AUTORIZACION": "Ningún principio activo tiene la condición Con Aut (con_autorizacion en el petitorio).",
    "NO_RECETA_EXTENDIDA": "Todos los medicamentos tienen una duración de N días o menos, sin uso continuo. "
                           "Si la duración no está escrita, se puede inferir de cantidad ÷ (dosis × tomas al día).",
    "DNI_COINCIDE": "El DNI que aparece en la receta es el mismo que el cliente dio en el chat.",
    "SIN_PSIQUIATRIA": "El médico no es psiquiatra (especialidad, sello o nombre) y ningún diagnóstico empieza con "
                       "los prefijos CIE-10 de la lista (F = trastornos mentales).",
    "SIN_ONCOLOGIA": "El médico no es oncólogo (especialidad, sello o nombre) y ningún diagnóstico empieza con "
                     "los prefijos CIE-10 de la lista (C y D0 = neoplasias).",
    "SIN_DISFUNCION_ERECTIL": "Ningún diagnóstico es disfunción eréctil (por código CIE-10 o por la descripción).",
    "CLINICA_PERMITIDA": "La receta no viene de una clínica excluida (por nombre o RUC).",
    "SITEDS_VIGENTE": "Manual: la asesora de Express revisa en Splora que haya atención SITEDS en los últimos N días.",
    "TIPO_PLAN": "Manual: la asesora de Express revisa en Splora que el plan esté en la lista permitida.",
}

ETIQUETAS_PARAMETROS = {
    "umbral_ocr": "Umbral OCR (0 a 1)",
    "max_dias": "Máximo de días",
    "aceptar_match_difuso": "Aceptar coincidencia aproximada",
    "inferir_por_cantidad": "Inferir días por cantidad",
    "permitidos": "Planes permitidos (separados por coma)",
    "motivos_ignorados": "Motivos de la IA que se ignoran (separados por coma)",
    "si_receta_sin_dni": "Si la receta no muestra DNI",
    "palabras_especialidad": "Palabras de la especialidad (separadas por coma)",
    "palabras_clinica": "Palabras en el nombre del centro (separadas por coma)",
    "prefijos_cie10": "Prefijos CIE-10 (separados por coma)",
    "si_no_se_lee": "Si no se lee el dato",
    "codigos_cie10": "Códigos CIE-10 (separados por coma)",
    "palabras_diagnostico": "Palabras en el diagnóstico (separadas por coma)",
    "si_sin_diagnosticos": "Si la receta no muestra diagnósticos",
    "clinicas": "Clínicas excluidas (separadas por coma)",
    "rucs": "RUC excluidos (separados por coma)",
}
OPCIONES_PARAMETROS = {
    "si_receta_sin_dni": ["INDETERMINADO", "CUMPLE", "NO_CUMPLE"],
    "si_no_se_lee": ["INDETERMINADO", "CUMPLE", "NO_CUMPLE"],
    "si_sin_diagnosticos": ["INDETERMINADO", "CUMPLE", "NO_CUMPLE"],
}
RANGOS_PARAMETROS = {"umbral_ocr": (0.0, 1.0), "max_dias": (1, 365)}


# ──────────────────────────────────────────────────────────────
# Utilidades
# ──────────────────────────────────────────────────────────────
def _e(valor) -> str:
    return html.escape("" if valor is None else str(valor), quote=True)


def _json(valor, defecto):
    if valor is None:
        return defecto
    if isinstance(valor, (dict, list, bool, int, float)):
        return valor
    try:
        return json.loads(valor)
    except (TypeError, ValueError):
        return valor


def _fecha(valor) -> str:
    if not valor:
        return ""
    try:
        return valor.strftime("%d/%m/%Y %H:%M")
    except AttributeError:
        return str(valor)


RANGOS = (("hoy", "Hoy"), ("ayer", "Ayer"), ("semana", "Esta semana"), ("mes", "Este mes"))
TIPOS = (("todas", "Todas"), ("express", "Express"), ("no_express", "No express"))
MAX_DIAS_RANGO = 366
LIMITE_RECETAS = 100


def _parsear_dia(texto):
    try:
        return datetime.strptime(str(texto or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def filtro_desde(params) -> dict:
    """Lee rango / fecha_inicio / fecha_fin / tipo (de la URL o del formulario) y devuelve
    {"rango", "desde", "hasta", "tipo"} con fechas válidas (hasta inclusive). Por defecto: Hoy."""
    hoy = datetime.now(LIMA_TZ).date()
    rango = str(params.get("rango") or "hoy").strip().lower()
    tipo = str(params.get("tipo") or "todas").strip().lower()
    if tipo not in dict(TIPOS):
        tipo = "todas"
    if rango == "ayer":
        desde = hasta = hoy - timedelta(days=1)
    elif rango == "semana":
        desde, hasta = hoy - timedelta(days=hoy.weekday()), hoy      # lunes a hoy
    elif rango == "mes":
        desde, hasta = hoy.replace(day=1), hoy
    elif rango == "personalizado":
        desde = _parsear_dia(params.get("fecha_inicio")) or hoy
        hasta = _parsear_dia(params.get("fecha_fin")) or desde
        if hasta < desde:
            desde, hasta = hasta, desde
        if (hasta - desde).days >= MAX_DIAS_RANGO:
            desde = hasta - timedelta(days=MAX_DIAS_RANGO - 1)
    else:
        rango, desde, hasta = "hoy", hoy, hoy
    return {"rango": rango, "desde": desde, "hasta": hasta, "tipo": tipo}


def _qs_filtro(filtro: dict, **cambios) -> str:
    """Parámetros de URL del filtro (sin la llave), con cambios opcionales (ej. tipo='express')."""
    f = dict(filtro or {}, **cambios)
    params = {"rango": f.get("rango", "hoy"), "tipo": f.get("tipo", "todas")}
    if params["rango"] == "personalizado":
        params["fecha_inicio"] = str(f.get("desde"))
        params["fecha_fin"] = str(f.get("hasta"))
    return urlencode(params)


def _redireccion(key: str, mensaje: str, error: bool = False, filtro: dict = None):
    destino = f"/config-clasificacion?key={quote(key)}&{_qs_filtro(filtro or {})}&{'error' if error else 'ok'}={quote(mensaje)}"
    return ("", 303, {"Location": destino, "Cache-Control": "no-store"})


def _cerrar(conn, connector, cur=None):
    try:
        if cur is not None:
            cur.close()
    finally:
        conn.close()
        connector.close()


# ──────────────────────────────────────────────────────────────
# Entrada
# ──────────────────────────────────────────────────────────────
def handle_config_clasificacion(request, abrir_conexion, validar_key):
    if not validar_key(request):
        return ("<h1>403 - Acceso denegado</h1>", 403, HEADERS_HTML)
    key = request.args.get("key", "")
    if request.method == "POST":
        filtro = filtro_desde(request.form)
        try:
            return _procesar_post(request, abrir_conexion, key, filtro)
        except Exception as e:  # noqa: BLE001
            print(f"[ERROR] config-clasificacion: {e}")
            return _redireccion(key, f"No se pudo guardar: {e}", error=True, filtro=filtro)
    if request.method != "GET":
        return ("Método no permitido", 405, HEADERS_HTML)
    filtro = filtro_desde(request.args)
    try:
        datos = _leer_datos(abrir_conexion, filtro)
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] config-clasificacion: {e}")
        return (f"<h1>Error al leer la configuración</h1><p>{_e(e)}</p>"
                "<p>¿Se corrió sql/001_clasificacion_recetas.sql y sql/002_config_clasificacion_historial.sql?</p>",
                500, HEADERS_HTML)
    return (_render(datos, key, filtro, request.args.get("ok", ""), request.args.get("error", "")), 200, HEADERS_HTML)


# ──────────────────────────────────────────────────────────────
# Escritura
# ──────────────────────────────────────────────────────────────
def _procesar_post(request, abrir_conexion, key, filtro):
    def _redireccion_post(mensaje, error=False):
        return _redireccion(key, mensaje, error=error, filtro=filtro)

    form = request.form
    accion = form.get("accion", "")
    usuario = (form.get("usuario") or "").strip()[:60]
    if not usuario:
        return _redireccion_post("Escribe tu nombre antes de guardar (queda en el historial).", error=True)

    if accion == "guardar_motor":
        modo = (form.get("modo") or "").strip().upper()
        if modo not in ("SOMBRA", "ACTIVO"):
            return _redireccion_post("Modo inválido.", error=True)
        try:
            porcentaje = int(form.get("porcentaje_activacion", "0"))
        except ValueError:
            return _redireccion_post("El porcentaje debe ser un número entre 0 y 100.", error=True)
        if not 0 <= porcentaje <= 100:
            return _redireccion_post("El porcentaje debe estar entre 0 y 100.", error=True)
        valores = {
            "motor_activo": form.get("motor_activo") == "on",
            "modo": modo,
            "porcentaje_activacion": porcentaje,
        }
        conn, connector = abrir_conexion()
        cur = conn.cursor()
        try:
            for clave, valor in valores.items():
                cur.execute("""
                    INSERT INTO clasificacion_config (clave, valor, actualizado_por)
                    VALUES (%s, CAST(%s AS JSONB), %s)
                    ON CONFLICT (clave) DO UPDATE
                    SET valor = EXCLUDED.valor, actualizado_por = EXCLUDED.actualizado_por
                """, (clave, json.dumps(valor), usuario))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            _cerrar(conn, connector, cur)
        clasificacion._cache["t"] = 0.0
        return _redireccion_post(f"Motor guardado: {'encendido' if valores['motor_activo'] else 'APAGADO'}, "
                                 f"modo {modo}, {porcentaje}%.")

    if accion == "guardar_regla":
        codigo = (form.get("codigo") or "").strip().upper()
        conn, connector = abrir_conexion()
        cur = conn.cursor()
        try:
            cur.execute("SELECT parametros FROM clasificacion_reglas WHERE codigo = %s", (codigo,))
            fila = cur.fetchone()
            if fila is None:
                conn.rollback()
                return _redireccion_post(f"La regla {codigo} no existe.", error=True)
            actuales = _json(fila[0], {}) or {}
            nuevos, error = _parametros_desde_form(actuales, form)
            if error:
                conn.rollback()
                return _redireccion_post(f"{codigo}: {error}", error=True)
            activa = form.get("activa") == "on"
            cur.execute("""
                UPDATE clasificacion_reglas
                SET activa = %s, parametros = CAST(%s AS JSONB), actualizado_por = %s
                WHERE codigo = %s
            """, (activa, json.dumps(nuevos, ensure_ascii=False), usuario, codigo))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            _cerrar(conn, connector, cur)
        clasificacion._cache["t"] = 0.0
        return _redireccion_post(f"Regla {codigo} guardada ({'activa' if activa else 'apagada'}).")

    return _redireccion_post("Acción desconocida.", error=True)


def _parametros_desde_form(actuales: dict, form):
    """Reconstruye los parámetros respetando el tipo de cada valor actual. (nuevos, error)"""
    nuevos = {}
    for nombre, actual in actuales.items():
        campo = f"p_{nombre}"
        etiqueta = ETIQUETAS_PARAMETROS.get(nombre, nombre)
        if isinstance(actual, bool):
            nuevos[nombre] = form.get(campo) == "on"
        elif isinstance(actual, (int, float)):
            texto = (form.get(campo) or "").strip().replace(",", ".")
            try:
                valor = float(texto) if isinstance(actual, float) or "." in texto else int(texto)
            except ValueError:
                return None, f"{etiqueta} debe ser un número."
            minimo, maximo = RANGOS_PARAMETROS.get(nombre, (None, None))
            if minimo is not None and not (minimo <= valor <= maximo):
                return None, f"{etiqueta} debe estar entre {minimo} y {maximo}."
            nuevos[nombre] = valor
        elif isinstance(actual, list):
            texto = form.get(campo) or ""
            nuevos[nombre] = [x.strip().upper() for x in texto.split(",") if x.strip()]
        elif isinstance(actual, str):
            valor = (form.get(campo) or "").strip()
            opciones = OPCIONES_PARAMETROS.get(nombre)
            if opciones and valor not in opciones:
                return None, f"{etiqueta}: valor inválido."
            nuevos[nombre] = valor
        else:
            nuevos[nombre] = actual  # tipo no editable desde la página: se conserva
    return nuevos, None


# ──────────────────────────────────────────────────────────────
# Lectura
# ──────────────────────────────────────────────────────────────
def _leer_datos(abrir_conexion, filtro: dict) -> dict:
    conn, connector = abrir_conexion()
    cur = conn.cursor()
    try:
        cur.execute("SELECT clave, valor, actualizado_en, actualizado_por FROM clasificacion_config")
        config = {c: {"valor": _json(v, v), "en": en, "por": por} for c, v, en, por in cur.fetchall()}

        cur.execute("""
            SELECT codigo, nombre, activa, verificacion, parametros, orden, actualizado_en, actualizado_por
            FROM clasificacion_reglas ORDER BY orden, codigo
        """)
        reglas = [{
            "codigo": c, "nombre": n, "activa": bool(a), "verificacion": (v or "AUTOMATICA").upper(),
            "parametros": _json(p, {}) or {}, "orden": o, "en": en, "por": por,
        } for c, n, a, v, p, o, en, por in cur.fetchall()]

        # Rango por la fecha de la receta (recetas.created_at se guarda en hora de Lima), igual que /dashboard-recetas.
        desde = datetime.combine(filtro["desde"], datetime.min.time())
        hasta = datetime.combine(filtro["hasta"] + timedelta(days=1), datetime.min.time())
        rango = (desde, hasta)

        cur.execute("""
            SELECT date(r.created_at) AS dia,
                   count(*) AS total,
                   count(*) FILTER (WHERE rc.canal_sugerido = 'CALL_CENTER') AS express_sugerido,
                   count(*) FILTER (WHERE rc.canal_destino  = 'CALL_CENTER') AS express_real
            FROM receta_clasificaciones rc JOIN recetas r ON r.id = rc.receta_id
            WHERE r.created_at >= %s AND r.created_at < %s
            GROUP BY 1 ORDER BY 1 DESC
        """, rango)
        dias = [{"dia": d, "total": t, "sugerido": s, "real": r} for d, t, s, r in cur.fetchall()]

        cur.execute("""
            SELECT v->>'codigo' AS regla,
                   count(*) FILTER (WHERE v->>'estado' = 'NO_CUMPLE')     AS no_cumple,
                   count(*) FILTER (WHERE v->>'estado' = 'INDETERMINADO') AS indeterminado,
                   count(*) FILTER (WHERE v->>'estado' = 'ERROR')         AS error
            FROM receta_clasificaciones rc
            JOIN recetas r ON r.id = rc.receta_id,
            jsonb_array_elements(rc.validaciones) v
            WHERE r.created_at >= %s AND r.created_at < %s
              AND v->>'estado' IN ('NO_CUMPLE', 'INDETERMINADO', 'ERROR')
            GROUP BY 1 ORDER BY count(*) DESC
        """, rango)
        fallas = [{"regla": r, "no_cumple": n, "indeterminado": i, "error": e} for r, n, i, e in cur.fetchall()]

        # Últimas recetas clasificadas: solo la ruta del archivo en el bucket, nunca el archivo.
        condicion_tipo = {
            "express": "AND rc.canal_sugerido = 'CALL_CENTER'",
            "no_express": "AND rc.canal_sugerido <> 'CALL_CENTER'",
        }.get(filtro["tipo"], "")
        cur.execute(f"""
            SELECT r.id, r.created_at, r.archivo_url, r.archivos_urls,
                   rc.canal_sugerido, rc.canal_destino, rc.modo, rc.validaciones
            FROM receta_clasificaciones rc JOIN recetas r ON r.id = rc.receta_id
            WHERE r.created_at >= %s AND r.created_at < %s {condicion_tipo}
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT {LIMITE_RECETAS}
        """, rango)
        recetas = []
        for rid, creada, archivo, archivos, sugerido, destino, modo, validaciones in cur.fetchall():
            lista = _json(archivos, None)
            if not isinstance(lista, list) or not lista:
                lista = [archivo] if archivo else []
            recetas.append({
                "id": rid, "creada": creada, "archivos": [str(a) for a in lista if a],
                "express": sugerido == "CALL_CENTER", "destino": destino, "modo": modo,
                "validaciones": _json(validaciones, []) or [],
            })

        cur.execute("""
            SELECT codigo, activa_antes, activa_despues, parametros_antes, parametros_despues, cambiado_por, cambiado_en
            FROM clasificacion_reglas_historial ORDER BY cambiado_en DESC LIMIT 30
        """)
        historial = [{
            "tipo": "regla", "objeto": c, "antes": _resumen_cambio(aa, _json(pa, {})),
            "despues": _resumen_cambio(ad, _json(pd, {})), "por": por, "en": en,
        } for c, aa, ad, pa, pd, por, en in cur.fetchall()]

        cur.execute("SELECT to_regclass('clasificacion_config_historial') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("""
                SELECT clave, valor_antes, valor_despues, cambiado_por, cambiado_en
                FROM clasificacion_config_historial ORDER BY cambiado_en DESC LIMIT 30
            """)
            historial += [{
                "tipo": "motor", "objeto": c, "antes": json.dumps(_json(a, a), ensure_ascii=False),
                "despues": json.dumps(_json(d, d), ensure_ascii=False), "por": por, "en": en,
            } for c, a, d, por, en in cur.fetchall()]
        historial.sort(key=lambda h: h["en"] or datetime.min, reverse=True)
        historial = historial[:30]
    finally:
        _cerrar(conn, connector, cur)
    return {"config": config, "reglas": reglas, "dias": dias, "fallas": fallas, "historial": historial,
            "recetas": recetas}


def _resumen_cambio(activa, parametros) -> str:
    estado = "activa" if activa else "apagada"
    if parametros:
        return f"{estado} · {json.dumps(parametros, ensure_ascii=False)}"
    return estado


# ──────────────────────────────────────────────────────────────
# HTML
# ──────────────────────────────────────────────────────────────
def _campo_parametro(nombre, valor) -> str:
    etiqueta = _e(ETIQUETAS_PARAMETROS.get(nombre, nombre))
    campo = f"p_{_e(nombre)}"
    if isinstance(valor, bool):
        return (f'<label class="chk"><input type="checkbox" name="{campo}"{" checked" if valor else ""}> '
                f'{etiqueta}</label>')
    if isinstance(valor, (int, float)):
        paso = "0.01" if isinstance(valor, float) else "1"
        minimo, maximo = RANGOS_PARAMETROS.get(nombre, ("", ""))
        return (f'<label>{etiqueta}<input type="number" name="{campo}" value="{_e(valor)}" step="{paso}" '
                f'min="{_e(minimo)}" max="{_e(maximo)}" required></label>')
    if isinstance(valor, list):
        return (f'<label>{etiqueta}<input type="text" name="{campo}" '
                f'value="{_e(", ".join(str(x) for x in valor))}"></label>')
    if isinstance(valor, str):
        opciones = OPCIONES_PARAMETROS.get(nombre)
        if opciones:
            ops = "".join(f'<option{" selected" if o == valor else ""}>{_e(o)}</option>' for o in opciones)
            return f'<label>{etiqueta}<select name="{campo}">{ops}</select></label>'
        return f'<label>{etiqueta}<input type="text" name="{campo}" value="{_e(valor)}"></label>'
    return f'<label>{etiqueta}<code>{_e(json.dumps(valor, ensure_ascii=False))}</code></label>'


def _ocultos_filtro(filtro: dict) -> str:
    """Campos ocultos para que, tras guardar, la página vuelva con el mismo filtro."""
    campos = {"rango": filtro["rango"], "tipo": filtro["tipo"],
              "fecha_inicio": str(filtro["desde"]), "fecha_fin": str(filtro["hasta"])}
    return "".join(f'<input type="hidden" name="{n}" value="{_e(v)}">' for n, v in campos.items())


def _fila_regla(r, key, filtro) -> str:
    manual = r["verificacion"] == "MANUAL"
    sin_codigo = not manual and r["codigo"] not in clasificacion.REGLAS_AUTOMATICAS
    badge = ('<span class="badge manual">Manual · Splora</span>' if manual
             else '<span class="badge auto">Automática</span>')
    aviso = ('<div class="aviso-regla">Esta regla no tiene implementación en el servicio: '
             'aunque esté activa, no cuenta.</div>') if sin_codigo else ""
    parametros = "".join(_campo_parametro(n, v) for n, v in r["parametros"].items()) \
        or '<span class="suave">Sin parámetros</span>'
    modificado = (f'{_e(_fecha(r["en"]))}' + (f' · {_e(r["por"])}' if r["por"] else "")) if r["en"] else ""
    return f"""
    <form method="post" action="/config-clasificacion?key={_e(quote(key))}" class="regla{'' if r['activa'] else ' apagada'}">
      <input type="hidden" name="accion" value="guardar_regla">
      {_ocultos_filtro(filtro)}
      <input type="hidden" name="codigo" value="{_e(r['codigo'])}">
      <input type="hidden" name="usuario" class="usuario-oculto">
      <div class="regla-cab">
        <label class="switch" title="Encender o apagar">
          <input type="checkbox" name="activa"{' checked' if r['activa'] else ''}>
          <span class="pista"></span>
        </label>
        <div class="regla-nombre">
          <strong>{_e(r['nombre'])}</strong> <code>{_e(r['codigo'])}</code> {badge}
          <div class="suave">{_e(DESCRIPCIONES.get(r['codigo'], ''))}</div>
          {aviso}
        </div>
      </div>
      <div class="regla-params">{parametros}</div>
      <div class="regla-pie">
        <span class="suave">{modificado}</span>
        <button type="submit">Guardar</button>
      </div>
    </form>"""


def _motivo_receta(receta: dict, nombres: dict) -> str:
    """Primera regla automática que no dio CUMPLE (es la que la mandó a Entrega de medicamentos)."""
    if receta["express"]:
        return "Pasó todas las reglas automáticas"
    for v in receta["validaciones"]:
        if v.get("estado") in ("NO_CUMPLE", "INDETERMINADO", "ERROR"):
            nombre = nombres.get(v.get("codigo"), v.get("codigo") or "")
            detalle = str(v.get("detalle") or "").strip()
            estado = {"NO_CUMPLE": "no cumple", "INDETERMINADO": "ilegible o dudoso", "ERROR": "error"}[v["estado"]]
            texto = f"{nombre} ({estado})" + (f": {detalle}" if detalle else "")
            return texto[:160]
    return "Sin reglas activas o motor apagado"


def _barra_filtro(filtro: dict, key: str) -> str:
    base = f"/config-clasificacion?key={_e(quote(key))}"
    botones = "".join(
        f'<a class="rango{" activo" if filtro["rango"] == codigo else ""}" '
        f'href="{base}&amp;{_e(_qs_filtro(filtro, rango=codigo))}">{_e(nombre)}</a>'
        for codigo, nombre in RANGOS
    )
    personalizado = filtro["rango"] == "personalizado"
    return f"""
    <div class="card filtro">
      <div class="rangos">
        <strong>Periodo</strong>
        {botones}
        <button type="button" class="rango{' activo' if personalizado else ''}" id="btnPersonalizado">Personalizado</button>
        <span class="suave periodo-txt">Del {_e(filtro['desde'].strftime('%d/%m/%Y'))} al {_e(filtro['hasta'].strftime('%d/%m/%Y'))}</span>
      </div>
      <form method="get" action="/config-clasificacion" class="personalizado{' visible' if personalizado else ''}" id="formPersonalizado">
        <input type="hidden" name="key" value="{_e(key)}">
        <input type="hidden" name="rango" value="personalizado">
        <input type="hidden" name="tipo" value="{_e(filtro['tipo'])}">
        <label>Desde <input type="date" name="fecha_inicio" value="{_e(filtro['desde'])}" required></label>
        <label>Hasta <input type="date" name="fecha_fin" value="{_e(filtro['hasta'])}" required></label>
        <button type="submit">Aplicar</button>
      </form>
    </div>"""


def _tarjeta_recetas(d, filtro, key, nombres) -> str:
    bucket = os.environ.get("BUCKET_NAME", "") or "BUCKET"
    base = f"/config-clasificacion?key={_e(quote(key))}"
    total = sum(x["total"] for x in d["dias"])
    sugeridas = sum(x["sugerido"] for x in d["dias"])
    conteos = {"todas": total, "express": sugeridas, "no_express": total - sugeridas}
    pestanas = "".join(
        f'<a class="pestana{" activa" if filtro["tipo"] == codigo else ""}" '
        f'href="{base}&amp;{_e(_qs_filtro(filtro, tipo=codigo))}">{_e(nombre)} ({conteos[codigo]})</a>'
        for codigo, nombre in TIPOS
    )
    filas = []
    for rc in d["recetas"]:
        archivos = []
        for ruta in rc["archivos"]:
            uri = f"gs://{bucket}/{ruta}"
            comando = f"gcloud storage cp {uri} ."
            archivos.append(
                f'<div class="archivo"><code>{_e(ruta)}</code>'
                f'<button type="button" class="copiar" data-copiar="{_e(comando)}" title="Copiar: {_e(comando)}">Copiar comando</button></div>'
            )
        insignia = ('<span class="badge express">Express</span>' if rc["express"]
                    else '<span class="badge noexpress">No express</span>')
        derivada = "Medicamentos Express" if rc["destino"] == "CALL_CENTER" else "Entrega de medicamentos"
        if rc["modo"] != "ACTIVO":
            modo = f' <span class="suave">(modo {_e(str(rc["modo"]).lower())})</span>'
        elif rc["express"] and rc["destino"] != "CALL_CENTER":
            modo = ' <span class="suave">(no entró en el porcentaje)</span>'
        else:
            modo = ''
        filas.append(
            f"<tr><td>{_e(_fecha(rc['creada']))}</td><td>#{_e(rc['id'])}</td><td>{insignia}</td>"
            f"<td>{_e(_motivo_receta(rc, nombres))}</td><td>{_e(derivada)}{modo}</td>"
            f"<td>{''.join(archivos) or '<span class=suave>Sin archivo</span>'}</td></tr>"
        )
    cuerpo = "".join(filas) or "<tr><td colspan='6' class='suave'>No hay recetas clasificadas en el periodo.</td></tr>"
    aviso_limite = (f'<p class="suave">Se muestran las {LIMITE_RECETAS} más recientes del periodo.</p>'
                    if len(d["recetas"]) >= LIMITE_RECETAS else "")
    return f"""
  <div class="card">
    <h2>Últimas recetas clasificadas</h2>
    <p class="suave">Solo se muestra la ruta del archivo en el bucket <code>{_e(bucket)}</code>: esta página no abre ni descarga recetas.
      Para bajarla, copia el comando y ejecútalo en tu terminal con tu usuario de Google Cloud.</p>
    <div class="pestanas">{pestanas}</div>
    <div class="tabla-scroll">
    <table>
      <tr><th>Fecha</th><th>Receta</th><th>Clasificación</th><th>Motivo</th><th>Derivada a</th><th>Archivo en el bucket</th></tr>
      {cuerpo}
    </table>
    </div>
    {aviso_limite}
  </div>"""


def _render(d, key, filtro, ok, error) -> str:
    cfg = d["config"]
    motor_activo = bool(cfg.get("motor_activo", {}).get("valor", True))
    modo = str(cfg.get("modo", {}).get("valor", "SOMBRA")).upper()
    try:
        porcentaje = int(float(cfg.get("porcentaje_activacion", {}).get("valor", 0)))
    except (TypeError, ValueError):
        porcentaje = 0

    if not motor_activo:
        estado_txt, estado_cls = "Motor APAGADO: no clasifica, todo va a Entrega de medicamentos", "rojo"
    elif modo == "ACTIVO" and porcentaje > 0:
        estado_txt, estado_cls = f"ACTIVO: el {porcentaje}% de las recetas sencillas van a Medicamentos Express", "verde"
    elif modo == "ACTIVO":
        estado_txt, estado_cls = "ACTIVO al 0%: clasifica, pero aún no deriva a nadie a Express", "ambar"
    else:
        estado_txt, estado_cls = "SOMBRA: clasifica y registra; todo sigue yendo a Entrega de medicamentos", "ambar"

    total = sum(x["total"] for x in d["dias"])
    sugeridas = sum(x["sugerido"] for x in d["dias"])
    reales = sum(x["real"] for x in d["dias"])
    pct_sug = f"{(sugeridas * 100 / total):.0f}%" if total else "—"
    filas_dias = "".join(
        f"<tr><td>{_e(x['dia'].strftime('%d/%m') if hasattr(x['dia'], 'strftime') else x['dia'])}</td>"
        f"<td class='num'>{x['total']}</td><td class='num'>{x['sugerido']}</td><td class='num'>{x['real']}</td></tr>"
        for x in d["dias"]
    ) or "<tr><td colspan='4' class='suave'>No hay recetas clasificadas en el periodo.</td></tr>"
    nombres = {r["codigo"]: r["nombre"] for r in d["reglas"]}
    filas_fallas = "".join(
        f"<tr><td>{_e(nombres.get(x['regla'], x['regla']))}</td><td class='num'>{x['no_cumple']}</td>"
        f"<td class='num'>{x['indeterminado']}</td><td class='num'>{x['error']}</td></tr>"
        for x in d["fallas"]
    ) or "<tr><td colspan='4' class='suave'>Sin fallas registradas.</td></tr>"
    filas_hist = "".join(
        f"<tr><td>{_e(_fecha(h['en']))}</td><td>{_e(h['por'] or '')}</td>"
        f"<td>{'Motor' if h['tipo'] == 'motor' else 'Regla'}: <code>{_e(h['objeto'])}</code></td>"
        f"<td class='cambio'>{_e(h['antes'])}</td><td class='cambio'>{_e(h['despues'])}</td></tr>"
        for h in d["historial"]
    ) or "<tr><td colspan='5' class='suave'>Sin cambios registrados.</td></tr>"

    automaticas = "".join(_fila_regla(r, key, filtro) for r in d["reglas"] if r["verificacion"] != "MANUAL")
    manuales = "".join(_fila_regla(r, key, filtro) for r in d["reglas"] if r["verificacion"] == "MANUAL")
    mensaje = ""
    if ok:
        mensaje = f'<div class="msg ok">✅ {_e(ok)} Las demás instancias lo aplican en menos de 1 minuto.</div>'
    elif error:
        mensaje = f'<div class="msg err">⚠️ {_e(error)}</div>'
    url = f"/config-clasificacion?key={_e(quote(key))}"
    ahora = datetime.now(LIMA_TZ).strftime("%d/%m/%Y %H:%M")

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex">
<link rel="icon" type="image/x-icon" href="https://sntspe.com/assets/favicon_sanitas.ico">
<title>Reglas de clasificación de recetas — Sanitas</title>
<style>
  :root {{ --azul:#003b71; --azul-claro:#0072ce; --gris:#f4f6f8; --texto:#1f2937; --borde:#e2e8f0; --suave:#64748b; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; background: var(--gris); color: var(--texto); margin: 0; padding: 24px; }}
  .contenedor {{ max-width: 1100px; margin: 0 auto; }}
  h1 {{ color: var(--azul); margin: 0 0 4px; font-size: 24px; }}
  h2 {{ color: var(--azul); font-size: 16px; margin: 0 0 12px; }}
  .subtitulo {{ color: var(--suave); margin: 0 0 18px; font-size: 14px; }}
  .card {{ background: white; border: 1px solid var(--borde); border-radius: 10px; padding: 18px; margin-bottom: 18px; }}
  .suave {{ color: var(--suave); font-size: 12.5px; }}
  code {{ background: var(--gris); padding: 1px 6px; border-radius: 4px; font-size: 12px; }}
  .msg {{ padding: 10px 14px; border-radius: 8px; margin-bottom: 16px; font-size: 14px; }}
  .msg.ok {{ background: #ecfdf3; border: 1px solid #a7e3bd; }}
  .msg.err {{ background: #fef2f2; border: 1px solid #f3b4b4; }}
  .estado {{ display: inline-block; padding: 6px 12px; border-radius: 20px; font-weight: 600; font-size: 13px; margin-bottom: 14px; }}
  .estado.verde {{ background: #dcfce7; color: #166534; }}
  .estado.ambar {{ background: #fef3c7; color: #92400e; }}
  .estado.rojo  {{ background: #fee2e2; color: #991b1b; }}
  .usuario {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 14px; }}
  .usuario input {{ padding: 7px 10px; border: 1px solid var(--borde); border-radius: 6px; font-size: 14px; min-width: 220px; }}
  form.motor {{ display: flex; gap: 18px; align-items: flex-end; flex-wrap: wrap; }}
  label {{ display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: #475569; }}
  label.chk {{ flex-direction: row; align-items: center; gap: 6px; }}
  input[type=number], input[type=text], select {{ padding: 7px 9px; border: 1px solid var(--borde); border-radius: 6px; font-size: 14px; font-family: inherit; }}
  input[type=number] {{ width: 110px; }}
  input[type=text] {{ min-width: 340px; }}
  button {{ background: var(--azul-claro); color: white; border: none; padding: 8px 16px; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 13.5px; font-family: inherit; }}
  button:hover {{ background: var(--azul); }}
  .regla {{ border: 1px solid var(--borde); border-radius: 10px; padding: 14px; margin-bottom: 10px; }}
  .regla.apagada {{ background: #fafbfc; }}
  .regla.apagada .regla-nombre strong {{ color: var(--suave); }}
  .regla-cab {{ display: flex; gap: 14px; align-items: flex-start; }}
  .regla-nombre {{ flex: 1; font-size: 14px; }}
  .regla-nombre .suave {{ margin-top: 4px; }}
  .regla-params {{ display: flex; gap: 16px; flex-wrap: wrap; margin: 12px 0 0 58px; }}
  .regla-pie {{ display: flex; justify-content: space-between; align-items: center; margin: 12px 0 0 58px; }}
  .badge {{ font-size: 11px; padding: 2px 8px; border-radius: 10px; margin-left: 4px; white-space: nowrap; }}
  .badge.auto {{ background: #e0edfb; color: #0b4f8a; }}
  .badge.manual {{ background: #f3e8ff; color: #6b21a8; }}
  .aviso-regla {{ margin-top: 6px; color: #991b1b; font-size: 12.5px; }}
  .switch {{ position: relative; width: 44px; height: 24px; flex-shrink: 0; display: block; margin-top: 2px; }}
  .switch input {{ opacity: 0; width: 0; height: 0; }}
  .switch .pista {{ position: absolute; inset: 0; background: #cbd5e1; border-radius: 24px; cursor: pointer; transition: .15s; }}
  .switch .pista::before {{ content: ""; position: absolute; width: 18px; height: 18px; left: 3px; top: 3px; background: white; border-radius: 50%; transition: .15s; }}
  .switch input:checked + .pista {{ background: #16a34a; }}
  .switch input:checked + .pista::before {{ transform: translateX(20px); }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 18px; }}
  .kpis {{ display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 12px; }}
  .kpi {{ background: var(--gris); border-radius: 8px; padding: 10px 14px; min-width: 140px; }}
  .kpi .valor {{ font-size: 22px; font-weight: 700; color: var(--azul); }}
  .kpi .label {{ font-size: 12px; color: var(--suave); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th {{ text-align: left; padding: 7px 8px; background: var(--gris); color: #475569; font-weight: 600; }}
  td {{ padding: 7px 8px; border-bottom: 1px solid var(--borde); vertical-align: top; }}
  td.num, th.num {{ text-align: right; }}
  .filtro {{ padding: 14px 18px; }}
  .rangos {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 14px; }}
  .rangos strong {{ margin-right: 4px; }}
  .rango {{ display: inline-block; padding: 6px 14px; border: 1px solid var(--borde); border-radius: 18px; background: white;
            color: var(--texto); text-decoration: none; font-size: 13px; font-weight: 500; cursor: pointer; font-family: inherit; }}
  .rango:hover {{ background: var(--gris); }}
  .rango.activo {{ background: var(--azul-claro); border-color: var(--azul-claro); color: white; }}
  .periodo-txt {{ margin-left: auto; }}
  .personalizado {{ display: none; gap: 12px; align-items: flex-end; margin-top: 12px; }}
  .personalizado.visible {{ display: flex; flex-wrap: wrap; }}
  .personalizado input[type=date] {{ padding: 6px 8px; border: 1px solid var(--borde); border-radius: 6px; font-size: 14px; font-family: inherit; }}
  .pestanas {{ display: flex; gap: 6px; margin: 4px 0 12px; flex-wrap: wrap; }}
  .pestana {{ padding: 6px 14px; border-radius: 6px; background: var(--gris); color: var(--texto); text-decoration: none; font-size: 13px; }}
  .pestana.activa {{ background: var(--azul); color: white; }}
  .tabla-scroll {{ overflow-x: auto; }}
  .badge.express {{ background: #dcfce7; color: #166534; }}
  .badge.noexpress {{ background: #f1f5f9; color: #475569; }}
  .archivo {{ display: flex; gap: 8px; align-items: center; margin-bottom: 4px; }}
  .archivo code {{ word-break: break-all; }}
  button.copiar {{ background: white; color: var(--azul-claro); border: 1px solid var(--borde); padding: 3px 9px; font-size: 12px; font-weight: 500; white-space: nowrap; }}
  button.copiar:hover {{ background: var(--gris); }}
  td.cambio {{ font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 11.5px; word-break: break-word; max-width: 280px; }}
</style>
</head>
<body>
<div class="contenedor">
  <h1>Reglas de clasificación de recetas</h1>
  <p class="subtitulo">Decide qué recetas van a Medicamentos Express (Call Center) y cuáles a Entrega de medicamentos. Actualizado {_e(ahora)}.</p>
  {mensaje}
  {_barra_filtro(filtro, key)}

  <div class="card">
    <div class="usuario">
      <strong>Tu nombre</strong>
      <input type="text" id="usuario" maxlength="60" placeholder="Queda en el historial de cambios" autocomplete="name">
      <span class="suave">Obligatorio para guardar.</span>
    </div>
  </div>

  <div class="card">
    <h2>Motor</h2>
    <div class="estado {estado_cls}">{_e(estado_txt)}</div>
    <form method="post" action="{url}" class="motor" id="formMotor">
      <input type="hidden" name="accion" value="guardar_motor">
      {_ocultos_filtro(filtro)}
      <input type="hidden" name="usuario" class="usuario-oculto">
      <label class="chk"><input type="checkbox" name="motor_activo"{' checked' if motor_activo else ''}> Motor encendido</label>
      <label>Modo
        <select name="modo" id="selModo">
          <option value="SOMBRA"{' selected' if modo == 'SOMBRA' else ''}>SOMBRA (solo registra)</option>
          <option value="ACTIVO"{' selected' if modo == 'ACTIVO' else ''}>ACTIVO (deriva a Express)</option>
        </select>
      </label>
      <label>Porcentaje de activación
        <input type="number" name="porcentaje_activacion" id="inpPorcentaje" value="{porcentaje}" min="0" max="100" step="1" required>
      </label>
      <button type="submit">Guardar motor</button>
    </form>
    <p class="suave" style="margin-bottom:0">El porcentaje se aplica por celular: un mismo cliente siempre cae en el mismo grupo.
      Para volver atrás de inmediato, cambia el modo a SOMBRA.</p>
  </div>

  <div class="card">
    <h2>Reglas automáticas</h2>
    <p class="suave">Una receta va a Express solo si <strong>todas</strong> las reglas automáticas activas dan CUMPLE.
      Un dato ilegible o un error cuenta como no cumple.</p>
    {automaticas or '<p class="suave">No hay reglas automáticas.</p>'}
  </div>

  <div class="card">
    <h2>Verificaciones manuales (Splora)</h2>
    <p class="suave">No deciden la cola: aparecen como casillas obligatorias para la asesora de Medicamentos Express.
      Si una no cumple, la asesora devuelve el caso a Entrega de medicamentos.</p>
    {manuales or '<p class="suave">No hay verificaciones manuales.</p>'}
  </div>

  <div class="grid">
    <div class="card">
      <h2>Resumen del periodo</h2>
      <div class="kpis">
        <div class="kpi"><div class="valor">{total}</div><div class="label">Recetas clasificadas</div></div>
        <div class="kpi"><div class="valor">{sugeridas} <span style="font-size:14px">({pct_sug})</span></div><div class="label">Sencillas para Express</div></div>
        <div class="kpi"><div class="valor">{reales}</div><div class="label">Derivadas a Express</div></div>
      </div>
      <table>
        <tr><th>Día</th><th class="num">Recetas</th><th class="num">Sencillas</th><th class="num">A Express</th></tr>
        {filas_dias}
      </table>
    </div>
    <div class="card">
      <h2>Por qué no fueron sencillas</h2>
      <table>
        <tr><th>Regla</th><th class="num">No cumple</th><th class="num">Ilegible / dudoso</th><th class="num">Error</th></tr>
        {filas_fallas}
      </table>
      <p class="suave">Una receta puede fallar en varias reglas a la vez.</p>
    </div>
  </div>

  {_tarjeta_recetas(d, filtro, key, nombres)}

  <div class="card">
    <h2>Historial de cambios</h2>
    <table>
      <tr><th>Fecha</th><th>Quién</th><th>Qué</th><th>Antes</th><th>Después</th></tr>
      {filas_hist}
    </table>
  </div>
</div>
<script>
(function () {{
  var campo = document.getElementById('usuario');
  try {{ campo.value = localStorage.getItem('config_clasif_usuario') || ''; }} catch (e) {{}}
  campo.addEventListener('input', function () {{
    try {{ localStorage.setItem('config_clasif_usuario', campo.value.trim()); }} catch (e) {{}}
  }});
  document.querySelectorAll('form').forEach(function (f) {{
    f.addEventListener('submit', function (ev) {{
      var nombre = campo.value.trim();
      if (!nombre) {{
        ev.preventDefault();
        alert('Escribe tu nombre arriba antes de guardar.');
        campo.focus();
        return;
      }}
      var oculto = f.querySelector('.usuario-oculto');
      if (oculto) oculto.value = nombre;
      if (f.id === 'formMotor') {{
        var modo = document.getElementById('selModo').value;
        var pct = parseInt(document.getElementById('inpPorcentaje').value || '0', 10);
        if (modo === 'ACTIVO' && pct > 0 &&
            !confirm('Con esto el ' + pct + '% de las recetas sencillas de clientes reales irán a Medicamentos Express. ¿Continuar?')) {{
          ev.preventDefault();
        }}
      }}
    }});
  }});
  var btnPers = document.getElementById('btnPersonalizado');
  var formPers = document.getElementById('formPersonalizado');
  if (btnPers && formPers) {{
    btnPers.addEventListener('click', function () {{ formPers.classList.toggle('visible'); }});
  }}
  document.querySelectorAll('button.copiar').forEach(function (b) {{
    b.addEventListener('click', function () {{
      var texto = b.getAttribute('data-copiar');
      var listo = function () {{ var t = b.textContent; b.textContent = 'Copiado ✓'; setTimeout(function () {{ b.textContent = t; }}, 1500); }};
      try {{
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(texto).then(listo, function () {{ prompt('Copia el comando:', texto); }});
          return;
        }}
      }} catch (e) {{}}
      prompt('Copia el comando:', texto);
    }});
  }});
  if (window.history && window.history.replaceState && /[?&](ok|error)=/.test(location.search)) {{
    var limpio = location.search.replace(/[?&](ok|error)=[^&]*/g, '').replace(/^&/, '?');
    window.history.replaceState(null, '', location.pathname + limpio);
  }}
}})();
</script>
</body>
</html>"""
