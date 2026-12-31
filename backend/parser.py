"""Motor de conversión PDF -> Excel calibrado sobre el formato de salida de Estudio Dutto.

Salida: hoja 'Extractos' con columnas:
  fecha, descripcion, [detalle|referencia], importe, saldo, tipo_movimiento, fuente, imputacion
"""
import io
import re
import math
from datetime import datetime

import pdfplumber
from pypdf import PdfReader, PdfWriter
import openpyxl

try:
    import pytesseract
    pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    HAS_OCR = True
except Exception:
    HAS_OCR = False


# Todos los bancos/formatos que expone el frontend (id -> label)
BANCOS = {
    "santander": "Santander", "bbva": "BBVA", "bica": "BICA", "icbc": "ICBC",
    "icbc_dos": "ICBC_DOS", "galicia": "Galicia", "galicia_office_banking": "Galicia Office Banking",
    "galicia_eminent": "Galicia Eminent", "hsbc_dos": "HSBC_DOS", "supervielle": "Supervielle",
    "supervielle_v2": "Supervielle V2", "banco_neuquen": "Banco Neuquen",
    "banco_neuquen_v2": "Banco Neuquen V2", "banco_san_juan": "Banco San Juan",
    "coinag": "Banco Coinag", "banco_comercio": "Banco Comercio",
    "banco_cordoba": "Banco Cordoba", "banco_corrientes_v2": "Banco Corrientes V2",
    "banco_chaco": "Banco Chaco", "banco_chaco_v2": "Banco Chaco V2",
    "banco_chaco_v3": "Banco Chaco V3", "banco_ciudad": "Banco Ciudad",
    "banco_comafi": "Banco Comafi", "banco_credicoop": "Banco Credicoop",
    "banco_credicoop_cc": "Banco Credicoop Cta. Cte.", "brubank": "Brubank",
    "provincia": "Banco Provincia", "provincia_v2": "Banco Provincia V2",
    "mercado_pago": "Mercado Pago", "macro": "Macro", "macro_v2": "Macro V2",
    "macro_v3": "Macro V3", "banco_nacion": "Nacion", "banco_industrial": "Banco Industrial",
    "banco_patagonia": "Banco Patagonia", "banco_patagonia_v2": "Banco Patagonia V2",
    "banco_entre_rios": "Banco Entre Ríos", "banco_masventas": "Banco Masventas",
    "banco_la_rioja": "Banco La Rioja", "banco_la_pampa": "Banco La Pampa",
    "banco_formosa": "Banco Formosa", "banco_santa_cruz": "Banco Santa Cruz",
    "banco_santiago_del_estero": "Banco Santiago del Estero",
    "banco_municipal_rosario": "Banco Municipal de Rosario",
    "banco_municipal_rosario_cc": "Banco Municipal de Rosario Cta. Cte.",
    "banco_santafe": "Nuevo Banco de Santa Fe", "banco_santafe_v2": "Nuevo Banco de Santa Fe V2",
    "banco_tierra_del_fuego": "Banco Tierra del Fuego", "naranja": "Naranja",
    "naranja_2026": "Naranja 2026", "naranja_movimientos": "Naranja Movimientos",
    "banco_chubut": "Banco Chubut", "banco_hipotecario": "Banco Hipotecario",
    "banco_roela": "Banco Roela", "banco_roela_v2": "Banco Roela V2",
    "banco_mariva": "Banco Mariva", "liquidacion_granos": "Liquidación de Granos",
}

# Bancos cuyo PDF incluye una columna extra en el output real
EXTRA_COLUMN = {
    "galicia": "detalle", "galicia_office_banking": "detalle", "galicia_eminent": "detalle",
    "macro": "referencia", "macro_v2": "referencia", "macro_v3": "referencia",
    "santander": "referencia",
}

CAUSAS_SIN_MOVIMIENTOS = [
    "El PDF es una imagen o una foto, en vez del archivo descargado desde tu homebanking.",
    "El banco seleccionado no coincide con el extracto.",
    "El formato del banco cambió.",
]
ACCION_SIN_MOVIMIENTOS = "Verificá el formato esperado para el banco seleccionado y volvé a subir el archivo."

# Clasificador de imputación contable (reglas por palabra clave, prioridad arriba)
IMPUTACION_RULES = [
    ("Percep Ingresos Brutos", ["ing. brutos", "ingresos brutos", "percep", "sircreb", "arba", "retencion arba", "retención arba", "iibb"]),
    ("Impuesto al debito", ["ley 25413", "impuesto al debito", "impuesto al débito", "deb. ley", "perced.", "sello", "tasa gral"]),
    ("Impuesto al sello", ["cobro sellos", "impuesto al sello", "sellos caba"]),
    ("Percep IVA", ["retencion iva", "retención iva", "percepcion iva", "percepción iva", "iva perc", "perced"]),
    ("IVA", [r"\biva\b", "impuesto al valor agregado"]),
    ("Ganancias", ["ganancias", "retencion gan", "retención gan"]),
    ("Comisiones y gastos", ["com.", "comision", "comisión", "gastos", "cargo", "mantenimiento", "servicio", "fee"]),
    ("Intereses", ["interes", "interés", "rendimiento", "plazo fijo"]),
    ("Trans. Entre cuentas", ["transf propias", "transferencia propia", "entre cuentas", "trans. entre", "propia"]),
    ("Transferencias recibidas", ["transferencia recibida", "acreditacion", "acreditación", "deposito", "depósito", "cheque", "echeq"]),
    ("Deudores por ventas", ["cobro", "venta", "cliente", "factura", "recibo", "paypertic", "mercado pago", "mp ", "acuerdo"]),
    ("Sueldos y salarios", ["sueldo", "salario", "haberes", "liquidacion sueldo", "liquidación sueldo"]),
    ("Proveedores", ["pago", "proveedor", "n/d", "nd ", "debito automatico", "débito automático", "sircreb"]),
    ("Alquileres", ["alquiler", "locacion", "locación"]),
    ("Servicios", ["luz", "agua", "gas", "internet", "telefonia", "telefonía", "celular", "expensas"]),
    ("Caja", ["extraccion", "extracción", "retiro", "efectivo", "cajero", "caja"]),
]


class ConversionError(Exception):
    def __init__(self, code, detail, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.extra = extra


def parse_amount(raw):
    """Convierte importes con formato argentino (1.234,56 / 315.015,71- / (123,45)) a float."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    neg = False
    if s.endswith("-") or s.startswith("-"):
        neg = True
    if "(" in s and ")" in s:
        neg = True
    s = re.sub(r"[^\d,.\-]", "", s).replace("-", "")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        # 1.234,56 -> decimal ; 123,45 -> decimal ; 1,234 -> miles
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = parts[0].replace(".", "") + "." + parts[1]
        else:
            s = s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        v = float(s)
    except ValueError:
        return None
    if neg:
        v = -v
    return v


DATE_RE = re.compile(r"\b(\d{2})[/\-](\d{2})[/\-](\d{2,4})\b")
AMOUNT_RE = re.compile(r"\(?\s*\d{1,3}(?:[.\s]\d{3})*(?:,\d{1,2})?\)?-?|\(?\s*\d+(?:,\d{1,2})\)?-?")


def normalize_date(raw):
    m = DATE_RE.search(str(raw or ""))
    if not m:
        return None
    d, mo, y = m.groups()
    if len(y) == 4:
        y = y[2:]
    return f"{d}/{mo}/{y}"


def imputar(descripcion, preferences=None):
    """Devuelve la categoría contable para una descripción."""
    desc = (descripcion or "").lower()
    if preferences:
        # Las preferencias del usuario tienen prioridad (matcher por substring)
        for pref in preferences:
            needle = (pref.get("patron") or pref.get("keyword") or "").lower()
            cat = pref.get("imputacion") or pref.get("categoria")
            if needle and cat and needle in desc:
                return cat
    # Retenciones / percepciones de IVA tienen prioridad sobre la regla genérica de IVA
    if re.search(r"\biva\b", desc) and any(k in desc for k in ("retencion", "retención", "percep", "perced")):
        return "Percep IVA"
    for categoria, keywords in IMPUTACION_RULES:
        for kw in keywords:
            if kw.startswith("\\b"):
                if re.search(kw, desc):
                    return categoria
            elif kw in desc:
                return categoria
    return "Sin imputar"


def decrypt_if_needed(data, passwords=None):
    """Si el PDF está encriptado, intenta abrirlo con las passwords provistas."""
    reader = PdfReader(io.BytesIO(data))
    if not reader.is_encrypted:
        return data, None
    candidates = []
    if passwords:
        if isinstance(passwords, dict):
            candidates.extend(str(v) for v in passwords.values() if v)
        elif isinstance(passwords, list):
            candidates.extend(str(v) for v in passwords if v)
        else:
            candidates.append(str(passwords))
    candidates += ["", "1234", "123456", "0000"]
    for pwd in dict.fromkeys(candidates):
        try:
            if reader.decrypt(pwd):
                w = PdfWriter()
                for page in reader.pages:
                    w.add_page(page)
                out = io.BytesIO()
                w.write(out)
                return out.getvalue(), None
        except Exception:
            continue
    return None, [{"filename": "archivo.pdf", "status": "password_required"}]


def _is_header(line):
    low = " ".join(line).lower()
    return ("fecha" in low or "fec." in low) and any(
        k in low for k in ("descrip", "concepto", "movimiento", "detalle", "importe", "saldo", "debito", "débito", "credito", "crédito")
    )


def _split_words_to_line(words, y_tol=3.2):
    """Agrupa words de pdfplumber en líneas por coordenada y."""
    lines = []
    for w in sorted(words, key=lambda x: (round(x["top"], 1), x["x0"])):
        if lines and abs(lines[-1]["top"] - w["top"]) <= y_tol:
            lines[-1]["words"].append(w)
        else:
            lines.append({"top": w["top"], "words": [w]})
    for ln in lines:
        ln["words"].sort(key=lambda w: w["x0"])
        ln["text"] = " ".join(w["text"] for w in ln["words"])
    return lines


def _extract_tables(pdf):
    rows = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for page in doc.pages:
            for tbl in page.extract_tables() or []:
                for r in tbl:
                    cells = [(c or "").replace("\n", " ").strip() for c in r]
                    if any(cells):
                        rows.append(cells)
    return rows


def _parse_table_rows(rows, fuente, extra_col):
    """Intenta parsear filas de tablas detectadas por pdfplumber."""
    result = []
    header = None
    colmap = {}
    for cells in rows:
        low = [c.lower() for c in cells]
        joined = " ".join(low)
        if _is_header(low):
            header = joined
            colmap = {}
            for idx, c in enumerate(low):
                if "fecha" in c or "fec." in c:
                    colmap["fecha"] = idx
                elif any(k in c for k in ("descrip", "concepto", "movimiento", "detalle de")):
                    colmap.setdefault("descripcion", idx)
                elif "detalle" in c:
                    colmap["detalle"] = idx
                elif "referencia" in c or "comprob" in c:
                    colmap["referencia"] = idx
                elif "debito" in c or "débito" in c or c.startswith("deb"):
                    colmap["debito"] = idx
                elif "credito" in c or "crédito" in c or c.startswith("cred"):
                    colmap["credito"] = idx
                elif "importe" in c or "monto" in c or "valor" in c:
                    colmap["importe"] = idx
                elif "saldo" in c:
                    colmap["saldo"] = idx
            continue
        if header is None:
            continue
        fi = colmap.get("fecha")
        if fi is None or fi >= len(cells):
            continue
        fecha = normalize_date(cells[fi])
        if not fecha:
            continue
        desc = cells[colmap["descripcion"]] if "descripcion" in colmap and colmap["descripcion"] < len(cells) else ""
        saldo = parse_amount(cells[colmap["saldo"]]) if "saldo" in colmap and colmap["saldo"] < len(cells) else None
        importe = None
        tipo = None
        if "debito" in colmap and "credito" in colmap:
            d = parse_amount(cells[colmap["debito"]]) if colmap["debito"] < len(cells) else None
            cr = parse_amount(cells[colmap["credito"]]) if colmap["credito"] < len(cells) else None
            if d is not None and d != 0:
                importe, tipo = abs(d), "Debito"
            elif cr is not None and cr != 0:
                importe, tipo = abs(cr), "Credito"
        if importe is None and "importe" in colmap and colmap["importe"] < len(cells):
            v = parse_amount(cells[colmap["importe"]])
            if v is not None:
                importe = abs(v)
        if importe is None and saldo is not None and result:
            prev = result[-1].get("saldo")
            if prev is not None:
                importe = abs(saldo - prev)
        if importe is None:
            importe = 0.0
        if tipo is None:
            if saldo is not None and result and result[-1].get("saldo") is not None:
                delta = saldo - result[-1]["saldo"]
                tipo = "Debito" if delta < 0 else "Credito"
            else:
                tipo = "Credito"
        item = {
            "fecha": fecha,
            "descripcion": desc.strip(),
            "importe": round(importe, 2),
            "saldo": round(saldo, 2) if saldo is not None else None,
            "tipo_movimiento": tipo,
            "fuente": fuente,
        }
        ec = extra_col or ("detalle" if "detalle" in colmap else "referencia" if "referencia" in colmap else None)
        if ec == "detalle":
            item["detalle"] = cells[colmap["detalle"]].strip() if "detalle" in colmap and colmap["detalle"] < len(cells) else None
        elif ec == "referencia":
            item["referencia"] = cells[colmap["referencia"]].strip() if "referencia" in colmap and colmap["referencia"] < len(cells) else None
        result.append(item)
    return result


AMOUNT_WORD_RE = re.compile(
    r"^[-+]?\(?\s*\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?\s*\)?-?$|"
    r"^[-+]?\(?\s*\d+(?:,\d{1,2})\s*\)?-?$|"
    r"^[-+]?\(?\s*\d+(?:\.\d{1,2})\s*\)?-?$"
)
STRONG_AMOUNT_RE = re.compile(r",|\.\d{3}(?!\d)")


def _is_amount_word(text):
    return bool(AMOUNT_WORD_RE.match(text.strip())) and parse_amount(text) is not None


def _parse_lines(pdf, fuente, extra_col):
    """Parser posicional por líneas, anclando importes desde la derecha.

    Los extractos bancarios alinean el saldo (y a veces el importe) contra el
    margen derecho, por lo que las posiciones x del encabezado no siempre
    coinciden con las de los números. Se toman los tokens numéricos más a la
    derecha como saldo/importe y el resto de la línea como descripción.
    """
    lines_all = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for page in doc.pages:
            lines_all.extend(_split_words_to_line(page.extract_words(keep_blank_chars=False, use_text_flow=False)))

    header_idx = None
    xcols = {}
    for i, ln in enumerate(lines_all):
        if _is_header([w["text"] for w in ln["words"]]):
            header_idx = i
            for w in ln["words"]:
                t = w["text"].lower()
                x = (w["x0"] + w["x1"]) / 2
                if "fecha" in t or "fec." in t:
                    xcols["fecha"] = x
                elif any(k in t for k in ("descrip", "concepto", "movimiento")):
                    xcols.setdefault("descripcion", x)
                elif "detalle" in t:
                    xcols["detalle"] = x
                elif "referencia" in t or "comprob" in t:
                    xcols["referencia"] = x
                elif "debito" in t or "débito" in t or t.startswith("deb"):
                    xcols["debito"] = x
                elif "credito" in t or "crédito" in t or t.startswith("cred"):
                    xcols["credito"] = x
                elif "importe" in t or "monto" in t:
                    xcols["importe"] = x
                elif "saldo" in t:
                    xcols["saldo"] = x
            break

    result = []
    initial_saldo = None
    start = (header_idx + 1) if header_idx is not None else 0
    for ln in lines_all[start:]:
        text = ln["text"]
        fecha = normalize_date(text)
        words = sorted(ln["words"], key=lambda w: w["x0"])
        if fecha:
            # Separar la fecha del resto
            date_words = [w for w in words if DATE_RE.search(w["text"])]
            date_end = max((w["x1"] for w in date_words), default=0)
            body = [w for w in words if w["x0"] >= date_end - 1]

            # Tokens numéricos "fuertes" (con coma decimal o miles con punto)
            strong = [w for w in body if _is_amount_word(w["text"]) and STRONG_AMOUNT_RE.search(w["text"])]
            nums = strong if strong else [w for w in body if _is_amount_word(w["text"])]
            if not nums:
                continue
            first_num_x = nums[0]["x0"] - 2
            desc_words = [w["text"] for w in body if w["x1"] <= first_num_x]
            desc = re.sub(r"\s+", " ", " ".join(desc_words)).strip()

            # "Saldo inicial" no es un movimiento: solo establece la base
            if re.search(r"saldo\s+inicial", desc, re.I) and len(nums) == 1:
                initial_saldo = parse_amount(nums[0]["text"])
                continue

            saldo = parse_amount(nums[-1]["text"]) if "saldo" in xcols or len(nums) >= 2 else None
            if "saldo" in xcols and len(nums) >= 2:
                saldo = parse_amount(nums[-1]["text"])
            elif "saldo" in xcols and len(nums) == 1:
                saldo = parse_amount(nums[0]["text"])
            mov_nums = nums[:-1] if (saldo is not None and len(nums) >= 2 and "saldo" in xcols) else nums

            # Determinar importe y tipo (débito/crédito)
            has_deb = "debito" in xcols
            has_cred = "credito" in xcols
            prev_saldo = result[-1]["saldo"] if result and result[-1].get("saldo") is not None else initial_saldo
            if has_deb and has_cred and len(mov_nums) >= 2:
                deb_first = xcols["debito"] < xcols["credito"]
                d_val = abs(parse_amount(mov_nums[0 if deb_first else 1]["text"]))
                c_val = abs(parse_amount(mov_nums[1 if deb_first else 0]["text"]))
                if c_val > 0:
                    importe, tipo = c_val, "Credito"
                else:
                    importe, tipo = d_val, "Debito"
            elif mov_nums:
                importe = abs(parse_amount(mov_nums[-1]["text"]))
                if has_deb and not has_cred:
                    tipo = "Debito"
                elif has_cred and not has_deb:
                    tipo = "Credito"
                elif prev_saldo is not None and saldo is not None:
                    tipo = "Debito" if (saldo - prev_saldo) < 0 else "Credito"
                else:
                    tipo = "Credito"
            elif saldo is not None and prev_saldo is not None:
                importe = abs(saldo - prev_saldo)
                tipo = "Debito" if (saldo - prev_saldo) < 0 else "Credito"
            else:
                continue

            # La primera fila sin saldo previo conocido se marca 'Credito'
            if not result and prev_saldo is None:
                tipo = "Credito"

            item = {
                "fecha": fecha,
                "descripcion": desc.strip(),
                "importe": round(importe, 2),
                "saldo": round(saldo, 2) if saldo is not None else None,
                "tipo_movimiento": tipo,
                "fuente": fuente,
            }
            ec = extra_col or ("detalle" if xcols.get("detalle") is not None else "referencia" if xcols.get("referencia") is not None else None)
            if ec == "referencia" and "referencia" in xcols:
                # Códigos de comprobante: tokens numéricos cortos al inicio del cuerpo
                col_x = xcols["referencia"]
                refs = [w["text"] for w in body
                        if re.fullmatch(r"\d{3,8}", w["text"])
                        and (w["x0"] + w["x1"]) / 2 < col_x + 40
                        and w["x1"] < first_num_x]
                item["referencia"] = refs[0] if refs else None
            elif ec == "detalle" and "detalle" in xcols:
                col_x = xcols["detalle"]
                det = [w["text"] for w in body
                       if abs((w["x0"] + w["x1"]) / 2 - col_x) < 25 and w["x1"] < first_num_x]
                item["detalle"] = " ".join(det).strip() or None
            elif ec:
                item[ec] = None
            result.append(item)
        elif result and not _is_header([w["text"] for w in ln["words"]]) and not re.search(r"p[aá]gina|total|saldo al", text, re.I):
            # Continuación de descripción multilínea
            extra = re.sub(r"\s+", " ", text).strip()
            if extra and len(extra) < 200 and not any(_is_amount_word(w["text"]) for w in words):
                prev = result[-1]
                prev["descripcion"] = ((prev["descripcion"] or "") + " " + extra).strip()
    return result


def _ocr_pdf(pdf):
    """OCR local con Tesseract si el PDF es escaneado."""
    import pdf2image  # opcional
    textos = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for page in doc.pages:
            img = page.to_image(resolution=200).original
            try:
                textos.append(pytesseract.image_to_string(img, lang="spa"))
            except Exception:
                textos.append(pytesseract.image_to_string(img))
    return "\n".join(textos)


def convert_pdf(data, nombre_banco="galicia", filename="extracto.pdf", passwords=None, preferences=None):
    """Convierte un PDF a XLSX (bytes) siguiendo el esquema exacto de Estudio Dutto."""
    decrypted, challenge = decrypt_if_needed(data, passwords)
    if challenge:
        raise ConversionError("pdf_password_required", "El PDF está protegido con contraseña.", files=challenge)
    if decrypted is None:
        raise ConversionError("pdf_password_required", "Contraseña incorrecta.", files=challenge)
    data = decrypted

    extra_col = EXTRA_COLUMN.get(nombre_banco)
    # 1) tablas
    items = _parse_table_rows(_extract_tables(data), filename, extra_col)
    # 2) líneas posicionales
    if not items:
        items = _parse_lines(data, filename, extra_col)
    # 3) OCR si no hay texto (escaneado)
    if not items:
        with pdfplumber.open(io.BytesIO(data)) as doc:
            total_chars = sum(len(p.extract_text() or "") for p in doc.pages)
        if total_chars < 20 and HAS_OCR:
            try:
                text = _ocr_pdf(data)
                if len(text.strip()) > 20:
                    # construir un pdfplumber-like desde texto reconstruido no es trivial;
                    # se devuelve error guiando al usuario al flujo OCR
                    raise ConversionError("pdf_escaneado", "El PDF es un escaneo; iniciá la lectura OCR.", ocr_disponible=True)
            except ConversionError:
                raise
            except Exception:
                pass
        raise ConversionError(
            "sin_movimientos", "No pudimos extraer movimientos de los archivos.",
            causa="formato_cambiado", causas=CAUSAS_SIN_MOVIMIENTOS,
            accion=ACCION_SIN_MOVIMIENTOS, ocr_disponible=True,
        )

    for it in items:
        it["imputacion"] = imputar(it["descripcion"], preferences)

    # Esquema exacto de columnas
    ordered = ["fecha", "descripcion"]
    if extra_col == "detalle":
        ordered.append("detalle")
    elif extra_col == "referencia":
        # referencia va después de saldo (observado en macro)
        pass
    ordered += ["importe", "saldo"]
    if extra_col == "referencia":
        ordered.append("referencia")
    ordered += ["tipo_movimiento", "fuente", "imputacion"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Extractos"
    ws.append(ordered)
    for it in items:
        row = []
        for col in ordered:
            v = it.get(col)
            if col in ("importe", "saldo") and v is not None and (isinstance(v, float) and math.isnan(v)):
                v = None
            row.append(v)
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue(), items
