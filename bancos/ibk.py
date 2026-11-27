"""Adaptador Interbank (Interbank Empresas, cta. cte. soles …6744).

Aplica las mismas reglas que el robot (TransformacionIBK v0.2.0, CON-R6):
solo RECAUDACION con descripción SOLES-<código>; código de 12 dígitos = PSP TIN, otro código fuera;
PSP TIN repetido → solo la primera fila (decisión del 27 nov); monto = Abono;
operacion_id = <Nro. de operación>-<PSP TIN> (el Nro. se repite entre pagos distintos).
La carga manual debe dar el mismo resultado que el robot con el mismo archivo.
"""
import re
import unicodedata
from typing import BinaryIO

import pandas as pd

PATRON_CODIGO = r"^SOLES-(\S+)"
PATRON_PSPTIN = r"\d{12}"
MONEDAS = {"soles": "PEN"}

# Columnas obligatorias: nombre canónico → patrón sobre el nombre normalizado.
# "?" representa un carácter dañado por la codificación (ó → �).
COLUMNAS = {
    "Fecha de operación": r"fechadeoperaci[o?]n",
    "Nro. de operación":  r"nrodeoperaci[o?]n",
    "Movimiento":         r"movimiento",
    "Descripción":        r"descripci[o?]n",
    "Abono":              r"abono",
}


def _normalizar(nombre) -> str:
    """Minúsculas, sin tildes, espacios ni símbolos; cualquier otro carácter queda como '?'."""
    salida = []
    for ch in str(nombre).strip().lower():
        base = unicodedata.normalize("NFKD", ch)[0]
        if "a" <= base <= "z" or base.isdigit():
            salida.append(base)
        elif ch.isspace() or ch in "-_.:/()":
            continue
        else:
            salida.append("?")
    return "".join(salida)


def _texto(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if hasattr(v, "strftime"):
        return v.strftime("%d/%m/%Y")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def leer_eecc(archivo: BinaryIO) -> pd.DataFrame:
    """Lee el Excel «Movimientos_<cuenta>_<fecha>.xlsx»: cabecera con «Cuenta:», títulos en la fila 12.
    Se busca la fila de títulos por su contenido (no por posición fija).
    """
    archivo.seek(0)
    crudo = pd.read_excel(archivo, header=None, dtype=object)
    archivo.seek(0)

    # Moneda: la celda que sigue a «Cuenta:» (p. ej. «Corriente Soles 297-…»).
    moneda = None
    for i in range(min(len(crudo), 15)):
        fila = [c for c in crudo.iloc[i].tolist() if c is not None and not (isinstance(c, float) and pd.isna(c))]
        if fila and _normalizar(fila[0]) == "cuenta" and len(fila) > 1:
            texto = _normalizar(fila[1])
            moneda = next((m for clave, m in MONEDAS.items() if clave in texto), None)
            if moneda is None:
                raise ValueError(f"Cuenta no soportada (solo soles): {fila[1]!r}")
            break
    if moneda is None:
        raise ValueError("El archivo no tiene la estructura de Interbank (no se encontró «Cuenta:» en la cabecera).")

    fila_titulos = None
    for i in range(min(len(crudo), 30)):
        titulos = [_normalizar(t) for t in crudo.iloc[i]]
        if any(re.fullmatch(COLUMNAS["Movimiento"], t) for t in titulos) and \
           any(re.fullmatch(COLUMNAS["Abono"], t) for t in titulos):
            fila_titulos = i
            break
    if fila_titulos is None:
        raise ValueError("Columnas requeridas no encontradas en el archivo IBK: Movimiento, Abono.")

    titulos = [_normalizar(t) for t in crudo.iloc[fila_titulos]]
    posiciones = {}
    for canonico, patron in COLUMNAS.items():
        idx = next((i for i, t in enumerate(titulos) if re.fullmatch(patron, t)), None)
        if idx is not None:
            posiciones[canonico] = idx
    faltantes = [c for c in COLUMNAS if c not in posiciones]
    if faltantes:
        raise ValueError(f"Columnas requeridas no encontradas en el archivo IBK: {', '.join(faltantes)}")

    df = crudo.iloc[fila_titulos + 1:, list(posiciones.values())].copy()
    df.columns = list(posiciones.keys())
    df = df.dropna(how="all")
    for col in df.columns:
        df[col] = df[col].map(_texto)
    df.index = df.index - 1          # fila Excel = índice + 1 → errores muestran índice + 2
    df["moneda_ibk"] = moneda
    return df


def preprocesar_eecc(df: pd.DataFrame, ciclo: dict) -> pd.DataFrame:
    """Fecha del ciclo → RECAUDACION → PSP TIN → repetidos → monto.
    Deja en df.attrs["resumen"] los conteos de cada descarte (mismos nombres que el log del robot).
    Lanza ValueError si una fecha o un monto no se puede leer (cambio de formato).
    """
    fecha_ciclo = pd.Timestamp(ciclo["ventana_inicio"]).normalize()
    resumen = {"filas_archivo": len(df)}

    fechas = pd.to_datetime(df["Fecha de operación"].astype(str).str.strip(), format="%d/%m/%Y", errors="coerce")
    ilegibles = df.index[fechas.isna()]
    if len(ilegibles):
        i = ilegibles[0]
        raise ValueError(f"Fecha ilegible en la fila {i + 2}: {df.at[i, 'Fecha de operación']!r}. "
                         "Puede haber cambiado el formato del archivo.")
    del_dia = fechas.dt.normalize() == fecha_ciclo
    resumen["otro_dia"] = int((~del_dia).sum())
    df = df[del_dia].copy()
    resumen["filas_dia"] = len(df)

    # Solo recaudaciones. Fuera: N/A VARIOS · RES:, transferencias, cargos.
    es_recaudacion = df["Movimiento"].astype(str).str.strip().str.upper() == "RECAUDACION"
    resumen["no_recaudacion"] = int((~es_recaudacion).sum())
    df = df[es_recaudacion].copy()

    # Código después de SOLES-. Sin código → fuera. 12 dígitos = PSP TIN; otro código → fuera (11 nov).
    codigo = df["Descripción"].astype(str).str.strip().str.extract(PATRON_CODIGO, expand=False)
    resumen["sin_codigo"] = int(codigo.isna().sum())
    es_psptin = codigo.fillna("").str.fullmatch(PATRON_PSPTIN)
    resumen["sin_psptin"] = int((codigo.notna() & ~es_psptin).sum())
    df = df[es_psptin].copy()
    df["psptin_ibk"] = codigo[es_psptin]

    # PSP TIN repetido (dos abonos del mismo código) → solo la primera fila (27 nov, hasta respuesta de Samuel).
    duplicado = df["psptin_ibk"].duplicated(keep="first")
    resumen["repetidos"] = int(duplicado.sum())
    df = df[~duplicado].copy()

    montos = pd.to_numeric(df["Abono"].astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce")
    if montos.isna().any():
        i = montos.index[montos.isna()][0]
        raise ValueError(f"Abono ilegible en la fila {i + 2}: {df.at[i, 'Abono']!r}.")
    df["monto_ibk"] = montos.round(2)

    df["operacion_ibk"] = df["Nro. de operación"].astype(str).str.strip() + "-" + df["psptin_ibk"]
    df["fecha_ibk"] = fecha_ciclo.strftime("%Y-%m-%d")
    resumen["registros"] = len(df)
    resumen["monto_total"] = round(float(df["monto_ibk"].sum()), 2)
    df.attrs["resumen"] = resumen
    return df
