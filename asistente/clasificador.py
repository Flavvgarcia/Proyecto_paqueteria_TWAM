"""
El clasificador del asistente = MODELO + REGLA, como recomendar (modelo + reglas del negocio).

1. Modelo: TF-IDF (palabras y pedazos de letras) + regresión logística. Aprende del corpus
   a reconocer las 12 intenciones del negocio... y una 13a, "fuera_de_dominio".
2. Regla del dominio: si el mensaje NO tiene ni una palabra del vocabulario de paquetería
   (el que se aprendió del corpus) Y el modelo tampoco está seguro (< 50 %), es "fuera_de_dominio".

¿Por qué la regla? "fuera_de_dominio" es todo lo que NO es paquetería: recetas, futbol, poemas...
Con 40 ejemplos el modelo no puede aprender "todo lo demás": una frase de cocina que nunca vio
no se parece a nada y cae en cualquier intención. La regla lo resuelve al revés: en vez de
aprender lo que NO es del negocio, revisa si hay algo que SÍ lo sea.

Es un "estimador" de scikit-learn (fit / predict / predict_proba): así la validación cruzada
califica al sistema completo (modelo + regla), y se guarda en un solo .joblib.
"""
import numpy as np
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import FeatureUnion, Pipeline

from texto import normalizar

FUERA = "fuera_de_dominio"
# Palabras que no dicen nada del tema (salen en cualquier frase): no cuentan como "del negocio".
VACIAS = set("""a al algo como con cual cuales de del el en es esa ese eso esta este esto estoy fue ha
hay la las le les lo los me mi mis muy no nos o para pero por porque que quien se si sin
son su sus te tu tus un una uno unos y ya yo num ahi aqui alla mas menos tan tanto puede puedo
hacer hace hago tengo tiene tienes quiero quieres dime dame sabes saber eres""".split())
DUDA = 0.5   # la regla solo decide cuando el modelo tiene menos de esta confianza
RAIZ = 5   # se comparan las primeras 5 letras: "rastreo" y "rastrear" -> "rastr"; "envios" y "envio" -> "envio"


def raices(texto_normalizado):
    """Las raíces de las palabras con contenido: 'donde esta mi pedido folio' -> {'donde', 'pedid', 'folio'}"""
    return {p[:RAIZ] for p in texto_normalizado.split() if p not in VACIAS and len(p) >= 3}


def crear_pipeline(C=10):
    rasgos = FeatureUnion([
        ("palabras", TfidfVectorizer(preprocessor=normalizar, ngram_range=(1, 2), sublinear_tf=True)),
        ("letras", TfidfVectorizer(preprocessor=normalizar, analyzer="char_wb", ngram_range=(2, 5),
                                   sublinear_tf=True)),
    ])
    # C alto = confía más en los datos; balanced = ninguna intención pesa más por tener más ejemplos.
    return Pipeline([("rasgos", rasgos),
                     ("clasificador", LogisticRegression(C=C, max_iter=3000, class_weight="balanced"))])


class ClasificadorDeIntenciones(BaseEstimator, ClassifierMixin):
    def __init__(self, C=10, usar_regla=True):
        self.C = C
        self.usar_regla = usar_regla

    def fit(self, textos, intenciones):
        self.pipeline_ = crear_pipeline(self.C).fit(textos, intenciones)
        self.classes_ = self.pipeline_.classes_
        # Vocabulario del negocio: raíces de las frases que SÍ son del dominio, menos las que
        # también salen en las de fuera (esas no distinguen nada).
        dentro, fuera = set(), set()
        for t, i in zip(textos, intenciones):
            (fuera if i == FUERA else dentro).update(raices(normalizar(t)))
        self.vocabulario_ = dentro - fuera
        return self

    def es_del_negocio(self, texto):
        """True si el mensaje tiene al menos una raíz del vocabulario (o un folio)."""
        limpio = normalizar(texto)
        if "folio" in limpio.split():
            return True
        palabras = raices(limpio)
        return not palabras or bool(palabras & self.vocabulario_)   # sin palabras útiles ("ok"): decide el modelo

    def predict_proba(self, textos):
        p = self.pipeline_.predict_proba(textos)
        if self.usar_regla and FUERA in self.classes_:
            fuera = list(self.classes_).index(FUERA)
            for fila, texto in enumerate(textos):
                # Las dos cosas: sin palabras del negocio Y el modelo dudando. Si el modelo está muy
                # seguro (p. ej. una palabra nueva que el corpus no tenía, en una frase muy clara),
                # se le cree al modelo.
                if not self.es_del_negocio(texto) and p[fila].max() < DUDA:
                    p[fila] = 0.0
                    p[fila, fuera] = 1.0      # la regla manda: 100 % fuera del negocio
        return p

    def predict(self, textos):
        return self.classes_[np.asarray(self.predict_proba(textos)).argmax(axis=1)]
