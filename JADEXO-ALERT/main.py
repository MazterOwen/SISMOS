import re
import secrets
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import mysql.connector
import requests
from flask import (Flask, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)  # las sesiones se cierran al reiniciar
BASE = Path(__file__).resolve().parent

# Fuente oficial: Servicio Sismologico Nacional (UNAM), feed RSS publico
SSN_RSS_URL = "http://www.ssn.unam.mx/rss/ultimos-sismos.xml"
INTERVALO_SEGUNDOS = 600          # actualizacion automatica cada 10 minutos
HORA_CENTRO_MEXICO = timezone(timedelta(hours=-6))  # sin horario de verano desde 2022
RADIO_KM = 300                    # radio de interes alrededor de la region
PINOTEPA = (16.341, -98.053)      # referencia de la columna distancia

# Regiones disponibles (coordenadas aproximadas del centro de cada ciudad)
REGIONES = [
    ("Pinotepa Nacional, Oaxaca", 16.341, -98.053),
    ("Puerto Escondido, Oaxaca", 15.866, -97.067),
    ("Salina Cruz, Oaxaca", 16.196, -95.197),
    ("Oaxaca de Juarez, Oaxaca", 17.073, -96.726),
    ("Acapulco, Guerrero", 16.853, -99.823),
    ("Chilpancingo, Guerrero", 17.551, -99.500),
    ("Tuxtla Gutierrez, Chiapas", 16.753, -93.116),
    ("Tapachula, Chiapas", 14.901, -92.263),
    ("Colima, Colima", 19.245, -103.724),
    ("Guadalajara, Jalisco", 20.659, -103.349),
    ("Puebla, Puebla", 19.041, -98.206),
    ("Ciudad de Mexico", 19.433, -99.133),
]

NS = {"geo": "http://www.w3.org/2003/01/geo/wgs84_pos#"}
PATRON_TITULO = re.compile(r"^\s*([\d.]+),\s*(.+)$")
PATRON_FECHA = re.compile(r"Fecha:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})")
PATRON_PROF = re.compile(r"Profundidad:\s*([\d.]+)")
PATRON_CORREO = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

candado = threading.Lock()


# ---------- Base de datos ----------

def conectar():
    return mysql.connector.connect(
        host="localhost",
        user="root",
        password="",
        database="jadexo_alert",
    )


def db(sql, params=(), modo="none"):
    """modo: 'all' | 'one' | 'insert' (devuelve id) | 'none'."""
    conexion = conectar()
    try:
        cur = conexion.cursor(dictionary=True)
        cur.execute(sql, params)
        if modo == "all":
            resultado = cur.fetchall()
        elif modo == "one":
            resultado = cur.fetchone()
        elif modo == "insert":
            resultado = cur.lastrowid
        else:
            resultado = None
        conexion.commit()
        cur.close()
        return resultado
    finally:
        conexion.close()


def init_db():
    """Crea tablas y carga las regiones si no existen."""
    db("""
        CREATE TABLE IF NOT EXISTS regiones (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nombre VARCHAR(100) UNIQUE,
            latitud DOUBLE,
            longitud DOUBLE
        )""")
    db("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nombre VARCHAR(100),
            correo VARCHAR(150) UNIQUE,
            password_hash VARCHAR(255),
            region_id INT,
            creado DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (region_id) REFERENCES regiones(id)
        )""")
    for nombre, lat, lon in REGIONES:
        db("INSERT IGNORE INTO regiones (nombre, latitud, longitud) "
           "VALUES (%s, %s, %s)", (nombre, lat, lon))


# ---------- Sismos (SSN) y Haskell ----------

def obtener_sismos_ssn():
    """Lee el RSS del SSN y devuelve una lista de diccionarios (hora en UTC)."""
    respuesta = requests.get(
        SSN_RSS_URL, timeout=20,
        headers={"User-Agent": "HOWGeo/1.0 (proyecto escolar)"},
    )
    respuesta.raise_for_status()
    raiz = ET.fromstring(respuesta.content)

    sismos = []
    for item in raiz.iter("item"):
        titulo = item.findtext("title", default="")
        descripcion = item.findtext("description", default="")
        lat = item.findtext("geo:lat", namespaces=NS)
        lon = item.findtext("geo:long", namespaces=NS)

        m_titulo = PATRON_TITULO.match(titulo)
        m_fecha = PATRON_FECHA.search(descripcion)
        m_prof = PATRON_PROF.search(descripcion)
        if not (m_titulo and m_fecha and m_prof and lat and lon):
            continue

        hora_local = datetime.strptime(
            f"{m_fecha.group(1)} {m_fecha.group(2)}", "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=HORA_CENTRO_MEXICO)

        sismos.append({
            "id": f"SSN-{m_fecha.group(1)}T{m_fecha.group(2)}-{lat}-{lon}",
            "lugar": " ".join(m_titulo.group(2).split()),
            "magnitud": float(m_titulo.group(1)),
            "latitud": float(lat),
            "longitud": float(lon),
            "profundidad": float(m_prof.group(1)),
            "fecha": hora_local.astimezone(timezone.utc).replace(tzinfo=None),
        })
    return sismos


def calcular_distancias(referencia, coordenadas):
    """Envia el punto de referencia y los puntos a Motor.hs (Haskell).
    Devuelve una lista de textos con la distancia en km, o 'ERROR'."""
    if not coordenadas:
        return []
    entrada = f"{referencia[0]} {referencia[1]}\n" + "\n".join(
        f"{lat} {lon}" for lat, lon in coordenadas
    )
    proceso = subprocess.run(
        ["runghc", "Motor.hs"],
        input=entrada,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=BASE,
        timeout=120,
    )
    if proceso.returncode != 0:
        raise RuntimeError("Error al ejecutar Haskell: " + proceso.stderr)
    salida = proceso.stdout.splitlines()
    if len(salida) != len(coordenadas):
        raise RuntimeError("Haskell devolvio un numero inesperado de lineas")
    return salida


def actualizar_base():
    """Descarga sismos del SSN y los guarda en MySQL."""
    with candado:
        sismos = obtener_sismos_ssn()
        if not sismos:
            return 0
        distancias = calcular_distancias(
            PINOTEPA, [(s["latitud"], s["longitud"]) for s in sismos]
        )
        conexion = conectar()
        cursor = conexion.cursor()
        try:
            for s, d in zip(sismos, distancias):
                if d == "ERROR":
                    continue
                cursor.execute(
                    """
                    INSERT INTO sismos
                        (id, lugar, magnitud, latitud, longitud,
                         profundidad, distancia, fecha, fuente)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'SSN')
                    ON DUPLICATE KEY UPDATE
                        lugar = VALUES(lugar),
                        magnitud = VALUES(magnitud),
                        profundidad = VALUES(profundidad),
                        distancia = VALUES(distancia),
                        fecha = VALUES(fecha),
                        fuente = 'SSN'
                    """,
                    (s["id"], s["lugar"], s["magnitud"], s["latitud"],
                     s["longitud"], s["profundidad"], float(d), s["fecha"]),
                )
            conexion.commit()
        finally:
            cursor.close()
            conexion.close()
        return len(sismos)


def ciclo_automatico():
    """Hilo en segundo plano: actualiza la base cada INTERVALO_SEGUNDOS."""
    while True:
        try:
            print(f"[auto] SSN: {actualizar_base()} sismos procesados")
        except Exception as e:
            print(f"[auto] error: {e}")
        time.sleep(INTERVALO_SEGUNDOS)


# ---------- Autenticacion ----------

def login_requerido(f):
    @wraps(f)
    def envoltura(*args, **kwargs):
        if "usuario_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return envoltura


@app.route("/")
def inicio():
    return render_template("bienvenida.html")


@app.route("/registro", methods=["GET", "POST"])
def registro():
    regiones = db("SELECT id, nombre FROM regiones ORDER BY nombre", modo="all")
    error = None
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        correo = request.form.get("correo", "").strip().lower()
        password = request.form.get("password", "")
        region_id = request.form.get("region_id", "")

        if not nombre:
            error = "Escribe tu nombre."
        elif not PATRON_CORREO.match(correo):
            error = "El correo no es valido."
        elif len(password) < 6:
            error = "La contrasena debe tener al menos 6 caracteres."
        elif not region_id.isdigit():
            error = "Selecciona una region."
        else:
            try:
                uid = db(
                    "INSERT INTO usuarios (nombre, correo, password_hash, region_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (nombre, correo, generate_password_hash(password), int(region_id)),
                    modo="insert",
                )
                session["usuario_id"] = uid
                return redirect(url_for("panel"))
            except mysql.connector.IntegrityError as e:
                error = ("Ese correo ya esta registrado." if e.errno == 1062
                         else "La region seleccionada no es valida.")

    return render_template("auth.html", modo="registro", error=error,
                           regiones=regiones, datos=request.form)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        correo = request.form.get("correo", "").strip().lower()
        password = request.form.get("password", "")
        usuario = db("SELECT id, password_hash FROM usuarios WHERE correo = %s",
                     (correo,), modo="one")
        if usuario and check_password_hash(usuario["password_hash"], password):
            session["usuario_id"] = usuario["id"]
            return redirect(url_for("panel"))
        error = "Correo o contrasena incorrectos."
    return render_template("auth.html", modo="login", error=error,
                           regiones=[], datos=request.form)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("inicio"))


# ---------- Panel ----------

@app.route("/panel")
@login_requerido
def panel():
    usuario = db(
        "SELECT u.nombre, r.nombre AS region, r.latitud, r.longitud "
        "FROM usuarios u JOIN regiones r ON r.id = u.region_id WHERE u.id = %s",
        (session["usuario_id"],), modo="one")
    if usuario is None:
        session.clear()
        return redirect(url_for("login"))
    return render_template(
        "panel.html",
        nombre=usuario["nombre"],
        region={"nombre": usuario["region"], "lat": usuario["latitud"],
                "lon": usuario["longitud"]},
        radio_km=RADIO_KM,
    )


@app.route("/api/panel")
@login_requerido
def api_panel():
    dias = request.args.get("dias", "7")
    dias = int(dias) if dias in ("1", "3", "7", "30") else 7

    usuario = db(
        "SELECT r.nombre AS region, r.latitud, r.longitud "
        "FROM usuarios u JOIN regiones r ON r.id = u.region_id WHERE u.id = %s",
        (session["usuario_id"],), modo="one")

    desde = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=dias)
    filas = db(
        "SELECT lugar, magnitud, latitud, longitud, profundidad, fecha "
        "FROM sismos WHERE fecha >= %s ORDER BY fecha DESC",
        (desde,), modo="all")

    try:
        distancias = calcular_distancias(
            (usuario["latitud"], usuario["longitud"]),
            [(f["latitud"], f["longitud"]) for f in filas])
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    sismos = []
    for f, d in zip(filas, distancias):
        if d == "ERROR":
            continue
        km = float(d)
        if km <= RADIO_KM:
            sismos.append({
                "lugar": f["lugar"],
                "magnitud": f["magnitud"],
                "profundidad": f["profundidad"],
                "latitud": f["latitud"],
                "longitud": f["longitud"],
                "fecha": f["fecha"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "distancia": km,
            })

    cercanos = [s for s in sismos if s["distancia"] <= 100]
    maxima_cercana = max((s["magnitud"] for s in cercanos), default=0)
    if maxima_cercana >= 4.0:
        nivel = "alta"
        mensaje = (f"Hubo sismos de magnitud 4.0 o mayor a menos de 100 km "
                   f"en los ultimos {dias} dia(s).")
    elif maxima_cercana >= 3.0:
        nivel = "moderada"
        mensaje = (f"Hubo sismos de magnitud 3.0 a 3.9 a menos de 100 km "
                   f"en los ultimos {dias} dia(s).")
    else:
        nivel = "baja"
        mensaje = (f"No hay sismos de magnitud 3.0 o mayor a menos de 100 km "
                   f"en los ultimos {dias} dia(s).")

    lugares = Counter(s["lugar"] for s in sismos).most_common(5)

    return jsonify({
        "region": usuario["region"],
        "dias": dias,
        "radio_km": RADIO_KM,
        "sismos": sismos,
        "resumen": {
            "nivel": nivel,
            "mensaje": mensaje,
            "cercanos_100km": len(cercanos),
            "maxima_cercana": maxima_cercana,
        },
        "lugares": [{"lugar": l, "eventos": n} for l, n in lugares],
    })


# ---------- Actualizacion manual ----------

@app.route("/actualizar")
def actualizar():
    try:
        return jsonify({"eventos": actualizar_base()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    init_db()
    # use_reloader=False evita que el hilo automatico se inicie dos veces
    threading.Thread(target=ciclo_automatico, daemon=True).start()
    app.run(host="127.0.0.1", port=8000, debug=True, use_reloader=False)
