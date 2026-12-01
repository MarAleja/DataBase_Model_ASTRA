"""subir_thingspeak.py - reproduce una grabacion y manda a ThingSpeak un punto cada 15 s.

Para ver la grafica del modelo en un canal de ThingSpeak (dashboard de la cadena IoT).
La grabacion se corta en bloques (por defecto de 1 s). Por cada bloque se manda:
  field1  RMS de la senal SinArm del bloque, en mV
  field2  prediccion del modelo para el bloque: 0 = rest, 1 = neck up
  field3  porcentaje de ventanas de 100 ms del bloque que el modelo dice "neck up"

ThingSpeak gratis acepta una actualizacion cada 15 s como minimo, asi que una grabacion
de 15 s da 15 puntos y tarda unos 4 minutos. No se puede graficar la senal cruda a 1000 Hz.

Uso:
  python code/subir_thingspeak.py --archivo data/raw/P01_S01_R01.csv
  python code/subir_thingspeak.py --archivo data/raw/P01_S01_R01.csv --sin-red   # ensayo, no manda nada

La llave de escritura NUNCA va en el repositorio: THINGSPEAK_WRITE_KEY en .env (raiz del repo,
ignorado por git) o en Colab Secrets. Usen solo el codigo del participante (P01), sin nombres.
"""
import argparse
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from emg_cuello.caracteristicas import caracteristicas                      # noqa: E402
from emg_cuello.config import RAIZ, cargar_config                            # noqa: E402
from emg_cuello.datos import leer_registro                                   # noqa: E402
from emg_cuello.nube import _secreto                                         # noqa: E402
from emg_cuello.procesar import senal_sinarm                                 # noqa: E402

URL = "https://api.thingspeak.com/update.json"
INTERVALO_MINIMO_S = 15


def cargar_modelo(ruta):
    import joblib
    paquete = joblib.load(ruta)
    return paquete["model"], paquete["features"], paquete["name"]


def puntos_de_registro(df, cfg, modelo, columnas, bloque_s=1.0):
    """Registro crudo -> lista de dicts, uno por bloque, con rms_mv, prediccion y pct_arriba."""
    fs = cfg["fs_hz"]
    y = senal_sinarm(df, cfg)
    largo_ventana = int(round(cfg["windows"]["length_ms"] * fs / 1000.0))
    largo_bloque = int(round(bloque_s * fs))
    puntos = []
    for ini in range(0, len(y) - largo_bloque + 1, largo_bloque):
        bloque = y[ini:ini + largo_bloque]
        filas = []
        for a in range(0, len(bloque) - largo_ventana + 1, largo_ventana):
            c = caracteristicas(bloque[a:a + largo_ventana], fs)
            filas.append([c[n] for n in columnas])
        pred = modelo.predict(np.asarray(filas, dtype=float))
        pct = 100.0 * float(np.mean(pred == 1))
        puntos.append({
            "t_s": ini / fs,
            "fase": str(df["phase"].iloc[ini + largo_bloque // 2]),
            "rms_mv": 1000.0 * float(np.sqrt(np.mean(bloque ** 2))),
            "prediccion": 1 if pct > 50.0 else 0,
            "pct_arriba": pct,
        })
    return puntos


def enviar(llave, punto):
    """Manda un punto. ThingSpeak responde el numero de entrada, o 0 si no lo aceptó."""
    datos = urllib.parse.urlencode({
        "api_key": llave,
        "field1": f"{punto['rms_mv']:.3f}",
        "field2": punto["prediccion"],
        "field3": f"{punto['pct_arriba']:.1f}",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(URL, data=datos), timeout=20) as r:
        return r.read().decode().strip()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--archivo", nargs="+", required=True, help="una o mas grabaciones .csv")
    p.add_argument("--modelo", default=str(RAIZ / "models" / "modelo.joblib"))
    p.add_argument("--bloque", type=float, default=1.0, help="segundos por punto (1.0)")
    p.add_argument("--intervalo", type=float, default=INTERVALO_MINIMO_S,
                   help="segundos entre envios (minimo 15 en ThingSpeak gratis)")
    p.add_argument("--sin-red", action="store_true", help="ensayo: imprime, no manda ni espera")
    args = p.parse_args()

    if args.intervalo < INTERVALO_MINIMO_S and not args.sin_red:
        sys.exit(f"ThingSpeak gratis pide al menos {INTERVALO_MINIMO_S} s entre envios.")
    cfg = cargar_config()
    modelo, columnas, nombre = cargar_modelo(args.modelo)
    llave = None
    if not args.sin_red:
        llave = _secreto("THINGSPEAK_WRITE_KEY")
        if not llave:
            sys.exit("No encontre THINGSPEAK_WRITE_KEY. Ponganla en .env (raiz del repo) o en "
                     "Colab Secrets.")
    print(f"Modelo: {nombre}")
    primero = True
    for archivo in args.archivo:
        df = leer_registro(Path(archivo))
        for pt in puntos_de_registro(df, cfg, modelo, columnas, args.bloque):
            if not args.sin_red and not primero:
                time.sleep(args.intervalo)
            primero = False
            estado = ""
            if not args.sin_red:
                estado = " -> entrada " + enviar(llave, pt)
            print(f"{Path(archivo).name} t={pt['t_s']:4.0f}s fase={pt['fase']:<8} "
                  f"RMS={pt['rms_mv']:6.2f} mV  prediccion={pt['prediccion']} "
                  f"({pt['pct_arriba']:5.1f} % arriba){estado}")
    print("Listo.")


if __name__ == "__main__":
    main()
