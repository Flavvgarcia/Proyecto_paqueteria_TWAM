"""
Entrena el clasificador de intenciones del asistente con el corpus.

    python entrenar.py            (el Dockerfile lo corre solo al construir la imagen)

Lee   corpus/intenciones.csv   ~280 frases de ejemplo, cada una con su intención
      corpus/prueba.csv        40 frases NUEVAS (escritas distinto) para medirlo de verdad
Deja  modelo/asistente.joblib  el modelo entrenado + sus métricas

El clasificador (clasificador.py) = MODELO + REGLA:

  texto ──► normalizar ──► TF-IDF de palabras  (1 y 2 palabras: "donde esta", "mi pedido")  ─┐
                       └─► TF-IDF de letras    (pedazos de 2 a 5 letras: "rast", "astr"...)  ─┴─► Regresión logística ─► intención + probabilidad
  + regla: si no hay ni una palabra del vocabulario de paquetería ──► fuera_de_dominio

- TF-IDF convierte cada frase en un vector de números: cuánto pesa cada palabra en ESA frase
  (TF, frecuencia) contra qué tan común es en TODAS (IDF): "pedido" sale en muchas intenciones
  y pesa poco; "llover" sale casi solo en clima y pesa mucho.
- Los pedazos de letras aguantan errores de dedo: "rastrar" y "rastrear" comparten "rast", "astr".
- La regresión logística aprende un peso por cada (rasgo, intención) y da una PROBABILIDAD por
  intención. Esa probabilidad es la "confianza": si es baja, el asistente dice que no entendió
  en vez de adivinar.
"""
import csv
import time
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import Pipeline
from sklearn.svm import LinearSVC

from clasificador import ClasificadorDeIntenciones, crear_pipeline

AQUI = Path(__file__).resolve().parent
CORPUS = AQUI / "corpus" / "intenciones.csv"
PRUEBA = AQUI / "corpus" / "prueba.csv"
SALIDA = AQUI / "modelo" / "asistente.joblib"
# Debajo de esta confianza el asistente responde "no te entendí" (ver app.py).
UMBRAL = 0.30


def leer(ruta):
    with open(ruta, encoding="utf-8") as f:
        filas = [(r["texto"].strip(), r["intencion"].strip()) for r in csv.DictReader(f) if r["texto"].strip()]
    return [t for t, _ in filas], [i for _, i in filas]


if __name__ == "__main__":
    inicio = time.time()
    textos, intenciones = leer(CORPUS)
    textos_prueba, intenciones_prueba = leer(PRUEBA)
    nombres = sorted(set(intenciones))
    print(f"Corpus: {len(textos)} frases, {len(nombres)} intenciones "
          f"({min(intenciones.count(n) for n in nombres)}-{max(intenciones.count(n) for n in nombres)} por intención)")

    # 1) Validación cruzada: 5 veces se entrena con 4/5 del corpus y se califica con el 1/5 restante.
    #    Se compara el sistema completo contra el modelo solo y contra otros dos clasificadores con
    #    los MISMOS rasgos. Se queda la regresión logística + regla: además de acertar, da
    #    probabilidades (la confianza).
    pliegues = StratifiedKFold(n_splits=5, shuffle=True, random_state=7)
    print("\nValidación cruzada (5 pliegues) - exactitud promedio:")
    candidatos = {
        "Modelo + regla (el que se usa)": ClasificadorDeIntenciones(),
        "Solo el modelo (sin regla)": ClasificadorDeIntenciones(usar_regla=False),
        "Naive Bayes (sin regla)": Pipeline([("rasgos", crear_pipeline().named_steps["rasgos"]),
                                             ("clasificador", MultinomialNB(alpha=0.1))]),
        "SVM lineal (sin regla)": Pipeline([("rasgos", crear_pipeline().named_steps["rasgos"]),
                                            ("clasificador", LinearSVC(C=1))]),
    }
    resultados_cv = {}
    for nombre, modelo in candidatos.items():
        puntos = cross_val_score(modelo, textos, intenciones, cv=pliegues)
        resultados_cv[nombre] = puntos.mean()
        print(f"  {nombre:<32} {puntos.mean():.1%} (± {puntos.std():.1%})")

    # 2) Modelo final: con TODO el corpus.
    modelo = ClasificadorDeIntenciones().fit(textos, intenciones)

    print(f"\nVocabulario del negocio aprendido: {len(modelo.vocabulario_)} raíces de palabra")

    # 3) La prueba que importa: frases que el modelo nunca vio, escritas de otra forma.
    probabilidades = modelo.predict_proba(textos_prueba)
    predichas = modelo.classes_[probabilidades.argmax(axis=1)]
    confianzas = probabilidades.max(axis=1)
    exactitud = accuracy_score(intenciones_prueba, predichas)
    print(f"\nFrases nuevas (corpus/prueba.csv): {exactitud:.1%} de {len(textos_prueba)} correctas")
    print(classification_report(intenciones_prueba, predichas, zero_division=0))
    errores = [(t, r, p, c) for t, r, p, c in zip(textos_prueba, intenciones_prueba, predichas, confianzas) if r != p]
    if errores:
        print("Se equivocó en:")
        for t, real, pred, c in errores:
            print(f"  «{t}»  era {real}, dijo {pred} ({c:.0%})")
    bajas = int((confianzas < UMBRAL).sum())
    print(f"\nConfianza en frases nuevas: mediana {np.median(confianzas):.0%}; "
          f"{bajas} de {len(confianzas)} quedan bajo el umbral de {UMBRAL:.0%} (responde «no te entendí»)")

    print("\nMatriz de confusión (filas = intención real, columnas = la que dijo el modelo):")
    matriz = confusion_matrix(intenciones_prueba, predichas, labels=nombres)
    print("  " + " ".join(f"{n[:4]:>4}" for n in nombres))
    for n, fila in zip(nombres, matriz):
        print("  " + " ".join(f"{v:>4}" if v else "   ." for v in fila) + f"  {n}")

    SALIDA.parent.mkdir(exist_ok=True)
    joblib.dump({
        "modelo": modelo,
        "intenciones": list(modelo.classes_),
        "ejemplos": len(textos),
        "exactitud_cv": round(float(resultados_cv["Modelo + regla (el que se usa)"]), 4),
        "vocabulario": len(modelo.vocabulario_),
        "exactitud_prueba": round(float(exactitud), 4),
        "umbral": UMBRAL,
        "entrenado": time.strftime("%Y-%m-%d %H:%M"),
        "sklearn": sklearn.__version__,
    }, SALIDA)
    print(f"\nListo en {time.time() - inicio:.1f} s -> {SALIDA.relative_to(AQUI)}")
