"""
dashboard_dengue.py — Página /dashboard-dengue?key=...

Vigilancia de dengue a partir de las recetas leídas (solo lectura, no modifica la base de datos):
- Filtro por diagnóstico CIE-10: A97.0, A97.1, A97.2 y A97.9.
- Clínicas con más casos, medicamentos más solicitados y evolución en el tiempo.
- Lista de recetas con DNI del paciente, buscador, visor y descarga del archivo original.
- Aviso de recetas que mencionan dengue pero NO tienen uno de los 4 códigos (no suman en las cifras).

Qué es un "caso": un paciente (DNI leído en la receta), aunque haya enviado varias recetas en el periodo.
Si el DNI no se pudo leer, cada receta cuenta como un caso. El tipo del caso es el más grave encontrado.

Rutas:
  GET /dashboard-dengue?key=...&fecha_inicio=YYYY-MM-DD&fecha_fin=YYYY-MM-DD
  GET /dashboard-dengue/archivo?key=...&id=<receta>&n=<1..>              ver un archivo
  GET /dashboard-dengue/archivo?key=...&id=<receta>&n=<1..>&descargar=1  descargar un archivo
  GET /dashboard-dengue/archivo?key=...&id=<receta>&descargar=1          descargar la receta (ZIP si son varios)

Llave: si existe la variable de entorno DASHBOARD_DENGUE_KEY, solo entra esa llave.
Si no existe, se usa la misma de /dashboard-recetas (DASHBOARD_RECETAS_KEY).
"""

import hmac
import html
import io
import json
import os
import re
import unicodedata
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

LIMA_TZ = timezone(timedelta(hours=-5))
RUTA = "/dashboard-dengue"
DIAS_DEFECTO = 90      # rango inicial de la página
TOP = 15               # filas en los rankings
MAX_DIAS_DIARIO = 45   # hasta aquí el gráfico va por día; en rangos mayores, por semana epidemiológica

HEADERS_HTML = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",   # la llave viaja en la URL: no se la pasa a otros sitios
    "X-Robots-Tag": "noindex",
}

# codigo sin punto -> (codigo, nombre, etiqueta corta, gravedad, color)
TIPOS = {
    "A970": ("A97.0", "Dengue sin datos de alarma", "Sin datos de alarma", 2, "#eda100"),
    "A971": ("A97.1", "Dengue con datos de alarma", "Con datos de alarma", 3, "#e34948"),
    "A972": ("A97.2", "Dengue severo", "Severo", 4, "#7f1d1d"),
    "A979": ("A97.9", "Dengue, no especificado", "No especificado", 1, "#64748b"),
}

EXTENSIONES = {
    "application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png",
    "image/webp": "webp", "image/tiff": "tiff", "image/gif": "gif",
}


# ──────────────────────────────────────────────────────────────
# UTILIDADES
# ──────────────────────────────────────────────────────────────
def _e(valor) -> str:
    return html.escape(str(valor if valor is not None else ""), quote=True)


def _limpio(texto) -> str:
    """Mayúsculas, sin tildes y con espacios simples."""
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).upper()
    return re.sub(r"\s+", " ", t).strip()


def codigo_dengue(codigo):
    """'A97.0', 'a970', 'A97.O' o 'A97.0X' -> 'A970'. None si no es uno de los 4 códigos."""
    c = re.sub(r"[^A-Z0-9]", "", str(codigo or "").upper())
    c = c[:1] + c[1:].translate(str.maketrans("OIL", "011"))  # confusiones de OCR letra/número
    return c[:4] if c[:4] in TIPOS else None


def _dni(valor) -> str:
    d = re.sub(r"[^A-Z0-9]", "", _limpio(valor))
    d = re.sub(r"^(DNI|DOI)", "", d)
    return d if re.search(r"\d", d) else ""


def _clinica(valor) -> str:
    """Une variantes del mismo nombre: 'Clínica X S.A.C.' = 'CLINICA X SAC' = 'CLINICA X'."""
    c = re.sub(r"[^A-Z0-9&/ ]", " ", _limpio(valor).replace(".", ""))
    c = re.sub(r"\s+", " ", c).strip()
    c = re.sub(r" (SAC|SAA|SA|SRL|EIRL|S A C|S A)$", "", c)
    return c or "SIN IDENTIFICAR"


def _principio(principio, nombre) -> str:
    """Principio activo normalizado (los combinados, en orden alfabético); si falta, el nombre."""
    partes = sorted({p.strip() for p in re.split(r"[/+]", _limpio(principio)) if p.strip()})
    return " / ".join(partes) or _limpio(nombre)


def _archivos(archivos_urls, archivo_url) -> list:
    lista = archivos_urls
    if isinstance(lista, str):
        try:
            lista = json.loads(lista)
        except ValueError:
            lista = None
    if not isinstance(lista, list) or not lista:
        lista = [archivo_url] if archivo_url else []
    return [str(a) for a in lista if a]


def _dia(texto):
    try:
        return datetime.strptime(str(texto or ""), "%Y-%m-%d").date()
    except ValueError:
        return None


def _pct(parte, total) -> str:
    return f"{100 * parte / total:.1f}%" if total else "0%"


def _semana_epi(dia: date):
    """Semana epidemiológica (domingo a sábado; la SE 1 es la que tiene al menos 4 días de enero)."""
    domingo = dia - timedelta(days=(dia.weekday() + 1) % 7)
    anio = (domingo + timedelta(days=3)).year
    cuatro_enero = date(anio, 1, 4)
    primera = cuatro_enero - timedelta(days=(cuatro_enero.weekday() + 1) % 7)
    return domingo, (domingo - primera).days // 7 + 1


def _acceso(request, validar_key) -> bool:
    propia = os.environ.get("DASHBOARD_DENGUE_KEY", "")
    if propia:
        return hmac.compare_digest(request.args.get("key", "").encode(), propia.encode())
    return validar_key(request)


def _rango(args):
    hoy = datetime.now(LIMA_TZ).date()
    fin = _dia(args.get("fecha_fin")) or hoy
    inicio = _dia(args.get("fecha_inicio")) or fin - timedelta(days=DIAS_DEFECTO - 1)
    return (fin, inicio) if inicio > fin else (inicio, fin)


def _cerrar(conn, connector, cur):
    for recurso in (cur, conn, connector):
        try:
            if recurso is not None:
                recurso.close()
        except Exception as e:
            print(f"[WARN] dashboard-dengue: al cerrar conexion: {e}")


# ──────────────────────────────────────────────────────────────
# PUNTO DE ENTRADA DEL MÓDULO
# ──────────────────────────────────────────────────────────────
def handle_dashboard_dengue(request, abrir_conexion, validar_key, leer_archivo, detectar_mime):
    if request.method != "GET":
        return ("Metodo no permitido", 405, {"Content-Type": "text/plain; charset=utf-8"})
    if not _acceso(request, validar_key):
        return ("<h1>403 - Acceso denegado</h1>", 403, HEADERS_HTML)
    if request.path.rstrip("/") == f"{RUTA}/archivo":
        return _servir_archivo(request, abrir_conexion, leer_archivo, detectar_mime)

    inicio, fin = _rango(request.args)
    try:
        confirmadas, posibles = _leer_recetas(abrir_conexion, inicio, fin)
    except Exception as e:
        print(f"[ERROR] dashboard-dengue: {e}")
        return (_aviso("No se pudo cargar el dashboard. Revisa el log de Cloud Run."), 500, HEADERS_HTML)
    return (_render(calcular(confirmadas, inicio, fin), confirmadas, posibles,
                    inicio, fin, request.args.get("key", "")), 200, HEADERS_HTML)


def _aviso(texto) -> str:
    return (f'<!DOCTYPE html><html lang="es"><meta charset="UTF-8"><body style="font-family:Arial,sans-serif;'
            f'padding:24px;color:#1f2937"><p>{_e(texto)}</p></body></html>')


# ──────────────────────────────────────────────────────────────
# LECTURA DE DATOS
# ──────────────────────────────────────────────────────────────
# Trae todo lo que huela a dengue; la clasificación exacta (4 códigos) se hace en codigo_dengue().
CONDICION_DENGUE = r"""(
    regexp_replace(upper(COALESCE(rd.codigo, '')), '[^A-Z0-9]', '', 'g') ~ '^A9(7|[01]($|X))'
    OR COALESCE(rd.descripcion, '') ~* 'dengue'
)"""


def _leer_recetas(abrir_conexion, inicio: date, fin: date):
    """Devuelve (con uno de los 4 códigos, mencionan dengue con otro código), más recientes primero."""
    conn = connector = cur = None
    try:
        conn, connector = abrir_conexion()
        cur = conn.cursor()
        cur.execute(f"""
            SELECT r.id, r.created_at, r.dni_paciente, r.doi, r.nombre_paciente,
                   r.nombre_clinica, r.ruc_clinica, r.archivo_url, r.archivos_urls,
                   rd.codigo, rd.descripcion
            FROM recetas r
            JOIN receta_diagnosticos rd ON rd.receta_id = r.id
            WHERE r.created_at >= %s AND r.created_at < %s
              AND {CONDICION_DENGUE}
            ORDER BY r.created_at DESC, r.id DESC, rd.id
        """, (datetime.combine(inicio, datetime.min.time()),
              datetime.combine(fin + timedelta(days=1), datetime.min.time())))
        recetas = {}
        for rid, creada, dni, doi, nombre, clinica, ruc, archivo, archivos, codigo, descripcion in cur.fetchall():
            r = recetas.setdefault(rid, {
                "id": rid, "creada": creada, "dni": _dni(dni), "doi": _dni(doi),
                "nombre": _limpio(nombre), "clinica": _clinica(clinica), "ruc": str(ruc or "").strip(),
                "archivos": _archivos(archivos, archivo), "tipo": None, "otros": [], "meds": [],
            })
            tipo = codigo_dengue(codigo)
            if tipo and (r["tipo"] is None or TIPOS[tipo][3] > TIPOS[r["tipo"]][3]):
                r["tipo"] = tipo
            if not tipo:
                r["otros"].append(f"{str(codigo or '').strip() or 'Sin código'} · {_limpio(descripcion) or '-'}")

        if recetas:
            cur.execute("""
                SELECT receta_id, nombre_medicamento, principio_activo
                FROM receta_medicamentos
                WHERE receta_id = ANY(CAST(%s AS BIGINT[]))
                ORDER BY id
            """, (list(recetas),))
            for rid, nombre, principio in cur.fetchall():
                clave = _principio(principio, nombre)
                if clave:
                    recetas[rid]["meds"].append((clave, _limpio(nombre) or clave))
    finally:
        _cerrar(conn, connector, cur)

    todas = list(recetas.values())
    return [r for r in todas if r["tipo"]], [r for r in todas if not r["tipo"]]


# ──────────────────────────────────────────────────────────────
# CÁLCULOS
# ──────────────────────────────────────────────────────────────
def _clave_caso(r):
    return r["dni"] or f"receta-{r['id']}"


def calcular(recetas, inicio: date, fin: date) -> dict:
    casos, clinicas, medicamentos = {}, {}, {}
    for r in recetas:
        clave, gravedad = _clave_caso(r), TIPOS[r["tipo"]][3]

        caso = casos.setdefault(clave, {"tipo": r["tipo"], "desde": r["creada"].date()})
        caso["desde"] = min(caso["desde"], r["creada"].date())
        if gravedad > TIPOS[caso["tipo"]][3]:
            caso["tipo"] = r["tipo"]

        c = clinicas.setdefault(r["clinica"], {"casos": {}, "recetas": 0, "rucs": Counter()})
        c["recetas"] += 1
        c["casos"][clave] = max(gravedad, c["casos"].get(clave, 0))
        if r["ruc"] and r["clinica"] != "SIN IDENTIFICAR":
            c["rucs"][r["ruc"]] += 1

        for principio, nombres in _agrupar(r["meds"]).items():
            m = medicamentos.setdefault(principio, {"recetas": 0, "nombres": Counter()})
            m["recetas"] += 1            # una vez por receta, aunque esté repetido en ella
            m["nombres"].update(nombres)

    ranking = sorted(({
        "clinica": nombre, "casos": len(c["casos"]), "recetas": c["recetas"],
        "graves": sum(1 for g in c["casos"].values() if g >= 3),
        "ruc": c["rucs"].most_common(1)[0][0] if c["rucs"] else "",
    } for nombre, c in clinicas.items()), key=lambda c: (-c["casos"], -c["recetas"], c["clinica"]))

    meds = sorted(({
        "principio": p, "recetas": m["recetas"],
        "nombres": [n for n, _ in m["nombres"].most_common(4) if n != p][:3],
    } for p, m in medicamentos.items()), key=lambda m: (-m["recetas"], m["principio"]))

    por_tipo = Counter(c["tipo"] for c in casos.values())
    return {
        "casos": len(casos), "recetas": len(recetas), "por_tipo": por_tipo,
        "graves": por_tipo["A971"] + por_tipo["A972"],
        "sin_dni": sum(1 for r in recetas if not r["dni"]),
        "clinicas": ranking, "medicamentos": meds,
        "evolucion": _evolucion(casos.values(), inicio, fin),
    }


def _agrupar(meds) -> dict:
    grupos = {}
    for principio, nombre in meds:
        grupos.setdefault(principio, set()).add(nombre)
    return grupos


def _evolucion(casos, inicio: date, fin: date) -> dict:
    """Casos nuevos (primera receta del paciente en el rango) por día o por semana epidemiológica."""
    casos = list(casos)
    diario = (fin - inicio).days < MAX_DIAS_DIARIO
    if casos:                                    # no dibujar meses vacíos antes del primer caso
        primero = min(c["desde"] for c in casos)
        inicio = max(inicio, primero - timedelta(days=7))
    periodos, dia = [], inicio
    while dia <= fin:
        clave = dia if diario else _semana_epi(dia)[0]
        if not periodos or periodos[-1] != clave:
            periodos.append(clave)
        dia += timedelta(days=1)
    indice = {p: i for i, p in enumerate(periodos)}
    series = {t: [0] * len(periodos) for t in TIPOS}
    for c in casos:
        clave = c["desde"] if diario else _semana_epi(c["desde"])[0]
        series[c["tipo"]][indice[clave]] += 1
    if diario:
        etiquetas = [f"{p:%d/%m}" for p in periodos]
        detalle = [f"{p:%d/%m/%Y}" for p in periodos]
    else:
        etiquetas = [f"SE {_semana_epi(p)[1]}" for p in periodos]
        detalle = [f"SE {_semana_epi(p)[1]}: del {p:%d/%m/%Y} al {p + timedelta(days=6):%d/%m/%Y}" for p in periodos]
    return {"diario": diario, "etiquetas": etiquetas, "detalle": detalle, "series": series}


# ──────────────────────────────────────────────────────────────
# VER / DESCARGAR ARCHIVOS
# ──────────────────────────────────────────────────────────────
def _servir_archivo(request, abrir_conexion, leer_archivo, detectar_mime):
    try:
        receta_id = int(request.args.get("id", ""))
        n = int(request.args["n"]) if request.args.get("n") else None
    except ValueError:
        return (_aviso("Dirección no válida."), 400, HEADERS_HTML)
    if not 0 < receta_id < 2 ** 63:
        return (_aviso("Dirección no válida."), 400, HEADERS_HTML)
    descargar = request.args.get("descargar") == "1"

    # Solo se entregan recetas con diagnóstico de dengue, no cualquier receta de la base.
    conn = connector = cur = None
    try:
        conn, connector = abrir_conexion()
        cur = conn.cursor()
        cur.execute(f"""
            SELECT r.archivo_url, r.archivos_urls, r.dni_paciente
            FROM recetas r
            WHERE r.id = %s AND EXISTS (
                SELECT 1 FROM receta_diagnosticos rd WHERE rd.receta_id = r.id AND {CONDICION_DENGUE}
            )
        """, (receta_id,))
        fila = cur.fetchone()
    except Exception as e:
        print(f"[ERROR] dashboard-dengue archivo receta={receta_id}: {e}")
        return (_aviso("No se pudo consultar la receta. Revisa el log de Cloud Run."), 500, HEADERS_HTML)
    finally:
        _cerrar(conn, connector, cur)

    archivos = _archivos(fila[1], fila[0]) if fila else []
    if not archivos or (n is not None and not 1 <= n <= len(archivos)):
        return (_aviso("La receta no existe, no es de dengue o no tiene archivo guardado."), 404, HEADERS_HTML)

    dni = _dni(fila[2])
    base = f"receta_{receta_id}" + (f"_DNI_{dni}" if dni else "")
    elegidos = [n] if n is not None else list(range(1, len(archivos) + 1))
    try:
        contenidos = [(i, leer_archivo(archivos[i - 1])) for i in elegidos]
    except Exception as e:
        codigo = getattr(e, "code", None)
        print(f"[ERROR] dashboard-dengue archivo receta={receta_id} codigo={codigo}: {e}")
        if codigo == 404:
            return (_aviso("El archivo ya no está en Cloud Storage."), 404, HEADERS_HTML)
        if codigo == 403:
            return (_aviso("El servicio no tiene permiso para leer el bucket de recetas "
                           "(falta el rol Storage Object Viewer)."), 502, HEADERS_HTML)
        return (_aviso("No se pudo leer el archivo. Revisa el log de Cloud Run."), 502, HEADERS_HTML)

    print(f"[INFO] dashboard-dengue: receta={receta_id} archivos={elegidos} "
          f"{'descargada' if descargar else 'vista'}")

    def nombre(i, mime):
        sufijo = f"_{i}" if len(archivos) > 1 else ""
        return f"{base}{sufijo}.{EXTENSIONES.get(mime, 'bin')}"

    if len(contenidos) > 1:
        memoria = io.BytesIO()
        with zipfile.ZipFile(memoria, "w", zipfile.ZIP_STORED) as z:
            for i, contenido in contenidos:
                z.writestr(nombre(i, detectar_mime(contenido)), contenido)
        cuerpo, mime, archivo, descargar = memoria.getvalue(), "application/zip", f"{base}.zip", True
    else:
        i, cuerpo = contenidos[0]
        mime = detectar_mime(cuerpo) or "application/octet-stream"
        archivo = nombre(i, mime)
        descargar = descargar or mime not in EXTENSIONES   # tipo desconocido: nunca se abre en la página

    return (cuerpo, 200, {
        "Content-Type": mime,
        "Content-Disposition": f'{"attachment" if descargar else "inline"}; filename="{archivo}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    })


# ──────────────────────────────────────────────────────────────
# HTML
# ──────────────────────────────────────────────────────────────
def _qs(key, **extra) -> str:
    return _e(urlencode({"key": key, **extra}))


def _barra(valor, maximo, color="#0072ce") -> str:
    ancho = 100 * valor / maximo if maximo else 0
    return f'<div class="barra"><i style="width:{ancho:.1f}%;background:{color}"></i></div>'


def _etiqueta_tipo(tipo) -> str:
    codigo, nombre, corto, _, color = TIPOS[tipo]
    return f'<span class="tipo" title="{_e(nombre)}"><i style="background:{color}"></i>{codigo} {_e(corto)}</span>'


def _botones(r, key) -> str:
    if not r["archivos"]:
        return '<span class="gris">Sin archivo</span>'
    n = len(r["archivos"])
    titulo = f"Receta #{r['id']} · {r['nombre'] or 'Paciente sin nombre'} · DNI {r['dni'] or 'no legible'}"
    return (f'<button type="button" class="ver" data-id="{r["id"]}" data-n="{n}" data-titulo="{_e(titulo)}">'
            f'Ver{f" ({n})" if n > 1 else ""}</button> '
            f'<a class="bajar" href="{RUTA}/archivo?{_qs(key, id=r["id"], descargar=1)}">Descargar</a>')


def _fila_receta(r, key, diagnostico) -> str:
    if r["dni"]:
        dni = f"<b>{_e(r['dni'])}</b>"
    else:
        dni = '<span class="gris">No legible</span>'
        if r["doi"]:
            dni += f'<small>Doc. del chat: {_e(r["doi"])}</small>'
    meds = "; ".join(dict.fromkeys(n for _, n in r["meds"])) or "-"
    buscar = " ".join((str(r["id"]), r["dni"], r["doi"], r["nombre"], r["clinica"], _limpio(meds)))
    return (f'<tr data-b="{_e(buscar)}" data-t="{r["tipo"] or ""}">'
            f'<td class="nw">{r["creada"]:%d/%m/%Y}<small>#{r["id"]}</small></td>'
            f'<td class="nw">{dni}</td><td>{_e(r["nombre"] or "-")}</td><td>{_e(r["clinica"])}</td>'
            f'<td>{diagnostico}</td><td class="meds">{_e(meds)}</td>'
            f'<td class="nw">{_botones(r, key)}</td></tr>')


def _render(d, recetas, posibles, inicio, fin, key) -> str:
    hoy = datetime.now(LIMA_TZ).date()
    vacio = '<tr><td colspan="9" class="gris">Sin casos de dengue en las fechas elegidas.</td></tr>'

    atajos = "".join(
        f'<a class="{"activo" if (a, b) == (inicio, fin) else ""}" '
        f'href="{RUTA}?{_qs(key, fecha_inicio=a, fecha_fin=b)}">{t}</a>'
        for t, a, b in (
            ("7 días", hoy - timedelta(days=6), hoy), ("30 días", hoy - timedelta(days=29), hoy),
            ("90 días", hoy - timedelta(days=89), hoy), ("Este año", hoy.replace(month=1, day=1), hoy),
        ))

    identificadas = [c for c in d["clinicas"] if c["clinica"] != "SIN IDENTIFICAR"]
    destacado = ""
    if identificadas and d["medicamentos"]:
        c, m = identificadas[0], d["medicamentos"][0]
        destacado = (f'<p class="destacado">La clínica con más casos es <b>{_e(c["clinica"])}</b>: '
                     f'{c["casos"]} de {d["casos"]} ({_pct(c["casos"], d["casos"])}). '
                     f'El medicamento más solicitado es <b>{_e(m["principio"])}</b>: está en '
                     f'{m["recetas"]} de {d["recetas"]} recetas ({_pct(m["recetas"], d["recetas"])}).</p>')

    tipos = "".join(
        f'<tr><td>{_etiqueta_tipo(t)}</td><td class="num">{d["por_tipo"][t]}</td>'
        f'<td class="num gris">{_pct(d["por_tipo"][t], d["casos"])}</td></tr>' for t in TIPOS)

    max_c = max((c["casos"] for c in d["clinicas"]), default=0)
    filas_clinicas = "".join(
        f'<tr><td>{_e(c["clinica"])}<small>{"RUC " + _e(c["ruc"]) if c["ruc"] else ""}</small>'
        f'{_barra(c["casos"], max_c)}</td><td class="num"><b>{c["casos"]}</b><small>{_pct(c["casos"], d["casos"])}</small></td>'
        f'<td class="num">{c["graves"]}</td><td class="num">{c["recetas"]}</td></tr>'
        for c in d["clinicas"][:TOP]) or vacio

    max_m = max((m["recetas"] for m in d["medicamentos"]), default=0)
    filas_meds = "".join(
        f'<tr><td>{_e(m["principio"])}<small>{_e(" · ".join(m["nombres"]))}</small>'
        f'{_barra(m["recetas"], max_m)}</td><td class="num"><b>{m["recetas"]}</b>'
        f'<small>{_pct(m["recetas"], d["recetas"])}</small></td></tr>'
        for m in d["medicamentos"][:TOP]) or vacio

    bloque_posibles = ""
    if posibles:
        filas = "".join(_fila_receta(r, key, _e("; ".join(r["otros"]))) for r in posibles)
        bloque_posibles = f"""
  <details class="card posibles">
    <summary><b>{len(posibles)}</b> receta(s) mencionan dengue con otro código. No suman en las cifras de arriba.</summary>
    <p class="gris">Por ejemplo, un código incompleto (A97), uno antiguo (A90, A91) o un diagnóstico sin código. Conviene revisarlas a mano.</p>
    <div class="scroll"><table>
      <thead><tr><th>Fecha</th><th>DNI</th><th>Paciente</th><th>Clínica</th><th>Diagnóstico leído</th><th>Medicamentos</th><th>Receta</th></tr></thead>
      <tbody>{filas}</tbody></table></div>
  </details>"""

    evo = d["evolucion"]
    datos = json.dumps({
        "archivo": f"{RUTA}/archivo?{urlencode({'key': key})}",
        "etiquetas": evo["etiquetas"], "detalle": evo["detalle"],
        "series": [{"nombre": f"{TIPOS[t][0]} {TIPOS[t][2]}", "color": TIPOS[t][4], "datos": evo["series"][t]}
                   for t in TIPOS],
    }, ensure_ascii=False).replace("<", "\\u003c")

    valores = {
        "KEY": _e(key), "RUTA": RUTA, "INICIO": str(inicio), "FIN": str(fin),
        "PERIODO": f"Del {inicio:%d/%m/%Y} al {fin:%d/%m/%Y}", "ATAJOS": atajos, "DESTACADO": destacado,
        "CASOS": str(d["casos"]), "RECETAS": str(d["recetas"]),
        "GRAVES": str(d["graves"]), "PCT_GRAVES": _pct(d["graves"], d["casos"]),
        "N_CLINICAS": str(len(identificadas)), "SIN_DNI": str(d["sin_dni"]),
        "TITULO_EVOLUCION": "Casos nuevos por día" if evo["diario"] else "Casos nuevos por semana epidemiológica (SE)",
        "TIPOS": tipos, "CLINICAS": filas_clinicas, "MEDS": filas_meds, "TOP": str(TOP),
        "OPCIONES": "".join(f'<option value="{t}">{v[0]} {_e(v[2])}</option>' for t, v in TIPOS.items()),
        "FILAS": "".join(_fila_receta(r, key, _etiqueta_tipo(r["tipo"])) for r in recetas),
        "POSIBLES": bloque_posibles, "DATOS": datos,
    }
    # Un solo paso: lo que venga de la base de datos nunca se vuelve a interpretar como plantilla.
    return re.sub(r"@@([A-Z_]+)@@", lambda m: valores[m.group(1)], PLANTILLA)


PLANTILLA = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex">
<link rel="icon" type="image/x-icon" href="https://sntspe.com/assets/favicon_sanitas.ico">
<title>Dashboard Dengue — Sanitas</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
  :root { --azul:#003b71; --azul-claro:#0072ce; --gris:#f4f6f8; --texto:#1f2937; --suave:#5b6779; --borde:#e2e8f0; }
  * { box-sizing:border-box; }
  [hidden] { display:none !important; }
  body { font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif; background:var(--gris); color:var(--texto); margin:0; padding:24px; }
  h1 { color:var(--azul); margin:0 0 4px; font-size:26px; }
  h3 { margin:0 0 12px; color:var(--azul); font-size:15px; }
  .subtitulo { color:var(--suave); margin:0 0 20px; }
  .gris, small { color:var(--suave); }
  small { display:block; font-size:11.5px; margin-top:2px; }
  .card, .kpi, form.filtros { background:#fff; border:1px solid var(--borde); border-radius:10px; }
  .card { padding:18px; min-width:0; }
  form.filtros { padding:14px 18px; display:flex; gap:14px; align-items:flex-end; flex-wrap:wrap; margin-bottom:20px; }
  form.filtros label { display:flex; flex-direction:column; font-size:13px; color:var(--suave); gap:4px; }
  input, select { padding:8px 10px; border:1px solid #cbd5e1; border-radius:6px; font-size:14px; font-family:inherit; background:#fff; color:inherit; }
  form.filtros button { background:var(--azul-claro); color:#fff; border:0; padding:10px 18px; border-radius:6px; cursor:pointer; font-weight:600; }
  .atajos { display:flex; gap:6px; flex-wrap:wrap; }
  .atajos a { padding:9px 12px; border:1px solid #cbd5e1; border-radius:6px; font-size:13px; color:var(--azul); text-decoration:none; }
  .atajos a.activo { background:#e6f1fb; border-color:var(--azul-claro); font-weight:600; }
  .destacado { background:#fff; border:1px solid var(--borde); border-radius:10px; padding:14px 18px; margin:0 0 20px; line-height:1.5; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:14px; margin-bottom:20px; }
  .kpi { padding:16px; }
  .kpi .valor { font-size:28px; font-weight:700; color:var(--azul); }
  .kpi .label { font-size:13px; }
  .grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:20px; margin-bottom:20px; align-items:start; }
  .evolucion { grid-template-columns:minmax(0,2fr) minmax(0,1fr); }
  .lienzo { position:relative; height:280px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th { text-align:left; padding:8px; background:var(--gris); color:#475569; font-weight:600; }
  td { padding:9px 8px; border-bottom:1px solid var(--borde); vertical-align:top; overflow-wrap:anywhere; }
  .num { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .nw { white-space:nowrap; }
  .barra { height:8px; margin-top:6px; }
  .barra i { display:block; height:100%; min-width:2px; border-radius:0 4px 4px 0; }
  .tipo { display:inline-flex; gap:7px; align-items:baseline; }
  .tipo i { width:10px; height:10px; border-radius:2px; flex:none; }
  .scroll { overflow-x:auto; }
  .scroll table { min-width:980px; }
  .scroll td { overflow-wrap:break-word; }
  .meds { max-width:300px; font-size:12px; }
  .barra-lista { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
  .barra-lista input { flex:1 1 280px; max-width:460px; }
  .ver, .bajar, #mas, .visor button, .visor a { display:inline-block; padding:6px 11px; border-radius:6px; font-size:12.5px; font-weight:600; line-height:1.3; font-family:inherit; cursor:pointer; text-decoration:none; border:1px solid var(--azul-claro); color:var(--azul-claro); background:#fff; }
  .ver { background:var(--azul-claro); color:#fff; }
  #mas { margin-top:14px; }
  .posibles { margin-top:20px; border-color:#f0c36d; }
  .posibles summary { cursor:pointer; }
  .notas { color:var(--suave); font-size:12.5px; line-height:1.6; margin-top:20px; }
  .visor { width:min(960px,96vw); height:92vh; max-height:92vh; padding:0; border:0; border-radius:12px; overflow:hidden; }
  .visor[open] { display:flex; flex-direction:column; }
  .visor::backdrop { background:rgba(15,23,42,.65); }
  .visor header { display:flex; gap:10px; align-items:center; flex-wrap:wrap; padding:12px 16px; border-bottom:1px solid var(--borde); }
  .visor header b { flex:1 1 260px; font-size:14px; }
  .lamina { flex:1; min-height:0; overflow:auto; background:var(--gris); text-align:center; }
  .lamina img { max-width:100%; max-height:100%; cursor:zoom-in; vertical-align:top; }
  .lamina img.grande { max-width:none; max-height:none; width:200%; cursor:zoom-out; }
  .lamina iframe { width:100%; height:100%; border:0; display:block; }
  .lamina p { padding:40px 20px; margin:0; color:var(--suave); }
  .visor button:disabled { opacity:.4; cursor:default; }
  :focus-visible { outline:2px solid var(--azul-claro); outline-offset:2px; }
  @media (max-width:900px) { body { padding:14px; } .grid, .evolucion { grid-template-columns:minmax(0,1fr); } }
</style>
</head>
<body>
  <h1>Dashboard Dengue — Sanitas Perú</h1>
  <p class="subtitulo">@@PERIODO@@ · Diagnósticos A97.0, A97.1, A97.2 y A97.9</p>

  <form class="filtros" method="GET" action="@@RUTA@@">
    <input type="hidden" name="key" value="@@KEY@@">
    <label>Desde <input type="date" name="fecha_inicio" value="@@INICIO@@"></label>
    <label>Hasta <input type="date" name="fecha_fin" value="@@FIN@@"></label>
    <button type="submit">Filtrar</button>
    <div class="atajos">@@ATAJOS@@</div>
  </form>

  @@DESTACADO@@

  <div class="kpis">
    <div class="kpi"><div class="valor">@@CASOS@@</div><div class="label">Casos de dengue<small>Pacientes distintos por DNI</small></div></div>
    <div class="kpi"><div class="valor">@@GRAVES@@</div><div class="label">Con datos de alarma o severos<small>@@PCT_GRAVES@@ de los casos</small></div></div>
    <div class="kpi"><div class="valor">@@RECETAS@@</div><div class="label">Recetas con dengue<small>Un paciente puede enviar varias</small></div></div>
    <div class="kpi"><div class="valor">@@N_CLINICAS@@</div><div class="label">Clínicas con casos<small>Identificadas en la receta</small></div></div>
    <div class="kpi"><div class="valor">@@SIN_DNI@@</div><div class="label">Recetas sin DNI legible<small>Cada una cuenta como un caso</small></div></div>
  </div>

  <div class="grid evolucion">
    <div class="card"><h3>@@TITULO_EVOLUCION@@</h3><div class="lienzo"><canvas id="chartEvolucion"></canvas></div></div>
    <div class="card"><h3>Casos por tipo de dengue</h3>
      <table><thead><tr><th>Diagnóstico</th><th class="num">Casos</th><th class="num">%</th></tr></thead><tbody>@@TIPOS@@</tbody></table></div>
  </div>

  <div class="grid">
    <div class="card"><h3>Clínicas con más casos (top @@TOP@@)</h3>
      <table><thead><tr><th>Clínica</th><th class="num">Casos</th><th class="num">Alarma<br>o severo</th><th class="num">Recetas</th></tr></thead><tbody>@@CLINICAS@@</tbody></table></div>
    <div class="card"><h3>Medicamentos más solicitados (top @@TOP@@)</h3>
      <table><thead><tr><th>Principio activo y nombres en la receta</th><th class="num">Recetas</th></tr></thead><tbody>@@MEDS@@</tbody></table></div>
  </div>

  <div class="card">
    <h3>Pacientes y recetas</h3>
    <div class="barra-lista">
      <input type="search" id="buscar" placeholder="Buscar por DNI, paciente, clínica o medicamento" aria-label="Buscar" autocomplete="off">
      <select id="tipo" aria-label="Tipo de dengue"><option value="">Todos los tipos</option>@@OPCIONES@@</select>
      <span class="gris" id="conteo" aria-live="polite"></span>
    </div>
    <div class="scroll"><table>
      <thead><tr><th>Fecha</th><th>DNI</th><th>Paciente</th><th>Clínica</th><th>Diagnóstico</th><th>Medicamentos</th><th>Receta</th></tr></thead>
      <tbody id="filas">@@FILAS@@</tbody></table></div>
    <button type="button" id="mas" hidden>Mostrar más</button>
  </div>
  @@POSIBLES@@

  <p class="notas">Un caso es un paciente (DNI leído en la receta), aunque tenga varias recetas en el periodo; su tipo es el más grave encontrado.
  Si un paciente fue atendido en dos clínicas, cuenta en ambas. La fecha es la de recepción de la receta, no la del inicio de síntomas.
  Los datos salen de la lectura automática de recetas enviadas por clientes: no reemplazan la notificación epidemiológica oficial.</p>

  <dialog class="visor" id="visor">
    <header>
      <b id="vTitulo"></b>
      <button type="button" id="vAnterior">Anterior</button><span class="gris" id="vPagina"></span><button type="button" id="vSiguiente">Siguiente</button>
      <a id="vBajar" href="#">Descargar</a>
      <button type="button" id="vCerrar">Cerrar</button>
    </header>
    <div class="lamina" id="vLamina"></div>
  </dialog>

<script>
  const D = @@DATOS@@;
  const $ = id => document.getElementById(id);

  // ── Lista: búsqueda y "mostrar más" ─────────────────────────
  const PASO = 50;
  const filas = Array.from($('filas').rows);
  let limite = PASO;
  const limpiar = t => t.normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').toUpperCase().trim();
  function filtrar() {
    const palabras = limpiar($('buscar').value).split(/\\s+/).filter(Boolean);
    const tipo = $('tipo').value;
    let total = 0;
    filas.forEach(f => {
      const ok = (!tipo || f.dataset.t === tipo) && palabras.every(p => f.dataset.b.includes(p));
      if (ok) total++;
      f.hidden = !ok || total > limite;
    });
    $('conteo').textContent = total ? 'Mostrando ' + Math.min(total, limite) + ' de ' + total + ' recetas'
      : 'No hay recetas que coincidan en estas fechas. Prueba ampliando el rango.';
    $('mas').hidden = total <= limite;
  }
  $('buscar').addEventListener('input', () => { limite = PASO; filtrar(); });
  $('tipo').addEventListener('change', () => { limite = PASO; filtrar(); });
  $('mas').addEventListener('click', () => { limite += PASO; filtrar(); });
  filtrar();

  // ── Visor de recetas ────────────────────────────────────────
  let actual = { id: 0, n: 1, total: 1 };
  let pedido = 0, urlLocal = '';
  function poner(etiqueta, props) {
    const el = Object.assign(document.createElement(etiqueta), props);
    $('vLamina').replaceChildren(el);
    return el;
  }
  function soltar() {
    if (urlLocal) URL.revokeObjectURL(urlLocal);
    urlLocal = '';
  }
  async function cargar(url) {
    const mio = ++pedido;
    soltar();
    poner('p', { textContent: 'Cargando receta…' });
    try {
      const r = await fetch(url);
      const tipo = (r.headers.get('Content-Type') || '').split(';')[0];
      if (!r.ok) {
        const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
        throw new Error(doc.body.textContent.trim() || 'No se pudo abrir la receta.');
      }
      const contenido = await r.blob();
      if (mio !== pedido) return;   // ya se pidió otra página o se cerró el visor
      const sinVista = () => poner('p', { textContent: 'El navegador no puede mostrar este formato. Usa Descargar.' });
      if (tipo !== 'application/pdf' && !tipo.startsWith('image/')) return sinVista();
      urlLocal = URL.createObjectURL(contenido);
      if (tipo === 'application/pdf') return poner('iframe', { src: urlLocal, title: 'Receta en PDF' });
      const img = poner('img', { src: urlLocal, alt: 'Receta', title: 'Clic para ampliar o reducir', onerror: sinVista });
      img.addEventListener('click', () => img.classList.toggle('grande'));
    } catch (e) {
      if (mio === pedido) poner('p', { textContent: e.message || 'No se pudo abrir la receta.' });
    }
  }
  function mostrar() {
    const url = D.archivo + '&id=' + actual.id + '&n=' + actual.n;
    cargar(url);
    $('vBajar').href = url + '&descargar=1';
    $('vPagina').textContent = actual.n + ' de ' + actual.total;
    $('vAnterior').disabled = actual.n <= 1;
    $('vSiguiente').disabled = actual.n >= actual.total;
    ['vAnterior', 'vPagina', 'vSiguiente'].forEach(i => { $(i).hidden = actual.total < 2; });
  }
  document.addEventListener('click', e => {
    const b = e.target.closest('.ver');
    if (!b) return;
    actual = { id: b.dataset.id, n: 1, total: Number(b.dataset.n) };
    $('vTitulo').textContent = b.dataset.titulo;
    mostrar();
    $('visor').showModal();
  });
  $('vAnterior').addEventListener('click', () => { actual.n--; mostrar(); });
  $('vSiguiente').addEventListener('click', () => { actual.n++; mostrar(); });
  $('vCerrar').addEventListener('click', () => $('visor').close());
  $('visor').addEventListener('close', () => { pedido++; soltar(); $('vLamina').replaceChildren(); });

  // ── Evolución (va al final: si el CDN falla, lo demás sigue funcionando) ──
  new Chart($('chartEvolucion'), {
    type: 'bar',
    data: { labels: D.etiquetas, datasets: D.series.map(s => ({
      label: s.nombre, data: s.datos, backgroundColor: s.color, borderColor: '#fff', borderWidth: { top: 1 }, maxBarThickness: 34 })) },
    options: {
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { position: 'bottom', labels: { boxWidth: 10, boxHeight: 10 } },
        tooltip: { callbacks: {
          title: i => D.detalle[i[0].dataIndex],
          footer: i => 'Total: ' + i.reduce((a, x) => a + x.parsed.y, 0)
        } }
      },
      scales: {
        x: { stacked: true, grid: { display: false } },
        y: { stacked: true, beginAtZero: true, ticks: { precision: 0 }, grid: { color: '#e2e8f0' } }
      }
    }
  });
</script>
</body>
</html>"""
