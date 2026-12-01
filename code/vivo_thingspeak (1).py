"""vivo_thingspeak.py - lee el Arduino en vivo y manda a ThingSpeak un punto cada 15 s.

Mientras mueven el cuello, cada 15 s toma los ultimos 5 s de senal, los filtra (SinArm),
corta ventanas de 100 ms, calcula las 6 caracteristicas, las clasifica con el modelo y manda:
  field1  RMS de esos 5 s, en mV
  field2  prediccion: 0 = rest, 1 = neck up (mayoria de las ventanas)
  field3  porcentaje de ventanas que el modelo dice "neck up"

No guarda nada en data/ ni toca metadata.csv: es solo para ver la grafica. ThingSpeak gratis
pide 15 s como minimo entre envios, asi que el grafico se mueve cada 15 s, no cada segundo.

Uso:
  python code/vivo_thingspeak.py                      # Arduino, 2 minutos
  python code/vivo_thingspeak.py --duracion 300 --puerto COM8
  python code/vivo_thingspeak.py --simular --sin-red  # ensayo sin Arduino ni internet
Pare con Ctrl+C. La llave THINGSPEAK_WRITE_KEY va en .env (raiz del repo), nunca en GitHub.
Cierren el Arduino IDE (Serial Monitor y Plotter) antes de correrlo.
"""
import argparse
import collections
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

from emg_cuello.adquisicion import (ErrorAdquisicion, FuenteArduino,         # noqa: E402
                                    FuenteSimulada, buscar_puerto, parsear)
from emg_cuello.caracteristicas import caracteristicas                       # noqa: E402
from emg_cuello.config import RAIZ, cargar_config, plan_muestras             # noqa: E402
from emg_cuello.nube import _secreto                                         # noqa: E402
from emg_cuello.procesar import senal_sinarm                                 # noqa: E402
from subir_thingspeak import INTERVALO_MINIMO_S, cargar_modelo, enviar       # noqa: E402

CALENTAMIENTO_S = 2.0       # segundos extra al inicio para que los filtros se asienten


def punto_de_muestras(adc, cfg, modelo, columnas, ventana_s):
    """Muestras crudas del ADC -> un punto (rms_mv, prediccion, pct_arriba) de los ultimos ventana_s."""
    fs = cfg["fs_hz"]
    y = senal_sinarm(pd.DataFrame({"emg_adc": np.asarray(adc, dtype=np.int64)}), cfg)
    y = y[-int(round(ventana_s * fs)):]
    largo = int(round(cfg["windows"]["length_ms"] * fs / 1000.0))
    filas = []
    for a in range(0, len(y) - largo + 1, largo):
        c = caracteristicas(y[a:a + largo], fs)
        filas.append([c[n] for n in columnas])
    pred = modelo.predict(np.asarray(filas, dtype=float))
    pct = 100.0 * float(np.mean(pred == 1))
    return {"rms_mv": 1000.0 * float(np.sqrt(np.mean(y ** 2))),
            "prediccion": 1 if pct > 50.0 else 0, "pct_arriba": pct}


def abrir_fuente(args, cfg):
    if args.simular:
        ciclo = [("rest", 5), ("move", 5)] * (int(args.duracion // 10) + 2)
        fuente = FuenteSimulada(plan_muestras(ciclo, cfg["fs_hz"]), fs=cfg["fs_hz"])
        print("MODO SIMULADO: senal inventada (5 s reposo, 5 s movimiento, y se repite).")
        return fuente
    puerto = args.puerto
    if not puerto:
        candidatos = buscar_puerto()
        if len(candidatos) != 1:
            for dev, desc in candidatos:
                print(f"   {dev}   ({desc})")
            sys.exit("Indique el puerto con --puerto (el mismo del Arduino IDE).")
        puerto = candidatos[0][0]
    print(f"Abriendo {puerto} ...")
    try:
        fuente = FuenteArduino(puerto, cfg["serial_baud"])
    except Exception as e:
        sys.exit(f"No pude abrir {puerto}: {e}. Cierren el Arduino IDE (Serial Monitor/Plotter).")
    info = fuente.saludo()
    print(f"Arduino listo: {info}")
    if int(info.get("fs", 0)) != cfg["fs_hz"] or int(info.get("bits", 0)) != cfg["adc_bits"]:
        sys.exit("La Fs o los bits del sketch no coinciden con config/config.json.")
    return fuente


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--puerto", help="puerto serie del Arduino (por ejemplo COM8)")
    p.add_argument("--modelo", default=str(RAIZ / "models" / "modelo.joblib"))
    p.add_argument("--duracion", type=float, default=120.0, help="segundos totales (120)")
    p.add_argument("--intervalo", type=float, default=INTERVALO_MINIMO_S,
                   help="segundos entre envios (minimo 15 en ThingSpeak gratis)")
    p.add_argument("--ventana", type=float, default=5.0, help="segundos de senal por punto (5)")
    p.add_argument("--simular", action="store_true", help="senal inventada, sin Arduino")
    p.add_argument("--sin-red", action="store_true", help="imprime, no manda a ThingSpeak")
    args = p.parse_args()

    if args.intervalo < INTERVALO_MINIMO_S and not args.sin_red:
        sys.exit(f"ThingSpeak gratis pide al menos {INTERVALO_MINIMO_S} s entre envios.")
    cfg = cargar_config()
    fs = cfg["fs_hz"]
    modelo, columnas, nombre = cargar_modelo(args.modelo)
    llave = None
    if not args.sin_red:
        llave = _secreto("THINGSPEAK_WRITE_KEY")
        if not llave:
            sys.exit("No encontre THINGSPEAK_WRITE_KEY en .env (raiz del repo).")
    print(f"Modelo: {nombre}")

    fuente = abrir_fuente(args, cfg)
    minimo = int((args.ventana + CALENTAMIENTO_S) * fs)
    buf = collections.deque(maxlen=int((args.ventana + CALENTAMIENTO_S + 3) * fs))
    ultimo_n, siguiente_envio, enviados = -1, None, 0
    hilos = []

    def mandar(pt, numero):
        try:
            resp = enviar(llave, pt)
            print(f"   [ThingSpeak] punto {numero} -> entrada {resp}")
        except Exception as e:                      # sin internet: se sigue leyendo
            print(f"   [ThingSpeak] punto {numero} no se mando: {e}")

    inicio = time.monotonic()
    fuente.iniciar()
    print(f"Leyendo en vivo {args.duracion:.0f} s. Muevan el cuello. Ctrl+C para parar.")
    try:
        while time.monotonic() - inicio < args.duracion:
            linea = fuente.leer_linea()
            if linea is None:
                continue
            muestras = parsear(linea)
            if muestras is not None:
                for n, adc in muestras:
                    if n > ultimo_n:
                        buf.append(adc)
                        ultimo_n = n
            if len(buf) < minimo:
                continue
            ahora = time.monotonic()
            if siguiente_envio is None or ahora >= siguiente_envio:
                siguiente_envio = ahora + args.intervalo
                enviados += 1
                pt = punto_de_muestras(list(buf), cfg, modelo, columnas, args.ventana)
                print(f"t={ahora - inicio:5.0f}s  RMS={pt['rms_mv']:6.2f} mV  "
                      f"prediccion={pt['prediccion']} ({pt['pct_arriba']:5.1f} % arriba)")
                if not args.sin_red:
                    h = threading.Thread(target=mandar, args=(pt, enviados), daemon=True)
                    h.start()
                    hilos.append(h)
    except KeyboardInterrupt:
        print("\nDetenido con Ctrl+C.")
    except ErrorAdquisicion as e:
        print(f"Error de adquisicion: {e}")
    finally:
        try:
            fuente.detener()
            fuente.cerrar()
        except Exception:
            pass
        for h in hilos:
            h.join(timeout=25)
    print(f"Listo. Puntos calculados: {enviados}.")


if __name__ == "__main__":
    main()
