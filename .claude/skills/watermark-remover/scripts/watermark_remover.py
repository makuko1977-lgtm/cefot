#!/usr/bin/env python3
"""
watermark_remover.py — Analiza y elimina marcas de agua de PDF propios o autorizados.

Subcomandos
-----------
  analyze  PDF                     Informe de candidatos (no modifica nada).
  remove   PDF -o SALIDA [opciones] Elimina las marcas seleccionadas.
  preview  PDF [-p N] -d DIR        Renderiza páginas a PNG para comprobarlas.

Qué detecta / elimina
---------------------
  1. Artefactos de marca de agua (Acrobat, Word, LibreOffice y otros):
       /Artifact <</Subtype /Watermark ...>> BDC ... EMC
  2. Capas opcionales (OCG) cuyo nombre contiene "watermark", "marca de agua"...
  3. Anotaciones de tipo /Watermark (y /Stamp solo con --stamps).
  4. Texto concreto (--text "BORRADOR"), en la página y en sus Form XObjects.
  5. Imágenes concretas (--image /Im3) o las que se repiten en todas las páginas
     (--repeated-images).

Qué NO puede hacer
------------------
  - PDF escaneados: la marca forma parte de la imagen de la página.
  - PDF cifrados sin contraseña: no se eluden protecciones.

Dependencias: pypdf>=4 (obligatoria), pypdfium2 (solo para `preview`).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

try:
    from pypdf import PdfReader, PdfWriter, PageObject
    from pypdf.generic import (
        ArrayObject, ContentStream, DecodedStreamObject, DictionaryObject, NameObject,
        StreamObject,
    )
except ImportError:  # pragma: no cover
    sys.exit("Falta pypdf: pip install pypdf")

WM_NAME_RE = re.compile(r"water\s*mark|marca\s*de\s*agua|filigrana|wasserzeichen|filigrane",
                        re.IGNORECASE)
TEXT_OPS = {b"Tj", b"TJ", b"'", b'"'}


# --------------------------------------------------------------------------- utilidades
def norm(s: str) -> str:
    """Minúsculas, sin acentos ni espacios: compara 'B O R R A D O R' con 'borrador'."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", "", s).casefold()


def resolve(obj):
    return obj.get_object() if hasattr(obj, "get_object") else obj


def open_pdf(path: str, password: str | None) -> PdfReader:
    reader = PdfReader(path)
    if reader.is_encrypted:
        if password is None:
            sys.exit("El PDF está cifrado. Indica la contraseña con --password "
                     "(la herramienta no elude protecciones).")
        if not reader.decrypt(password):
            sys.exit("Contraseña incorrecta.")
    return reader


def ocg_is_watermark(props: DictionaryObject | None, name) -> bool:
    """¿El recurso /Properties `name` es una capa (OCG/OCMD) con nombre de marca de agua?"""
    if props is None or name not in props:
        return False
    ocg = resolve(props[name])
    candidates = [ocg]
    if ocg.get("/Type") == "/OCMD":  # grupo de capas
        ocgs = resolve(ocg.get("/OCGs"))
        candidates = [resolve(o) for o in (ocgs if isinstance(ocgs, ArrayObject) else [ocgs]) if o]
    return any(WM_NAME_RE.search(str(c.get("/Name", ""))) for c in candidates)


def bdc_is_watermark(operands, props) -> bool:
    tag = operands[0] if operands else None
    prop = operands[1] if len(operands) > 1 else None
    if tag == "/Artifact":
        d = resolve(prop) if isinstance(prop, DictionaryObject) else None
        if isinstance(prop, NameObject) and props is not None and prop in props:
            d = resolve(props[prop])
        if isinstance(d, DictionaryObject) and d.get("/Subtype") == "/Watermark":
            return True
    if tag == "/OC" and isinstance(prop, NameObject):
        return ocg_is_watermark(props, prop)
    return False


# --------------------------------------------------------------------------- texto de un bloque BT…ET
def block_text(ops, resources, reader_pdf) -> str:
    """Texto real (con la codificación de la fuente) de un bloque BT…ET.

    Se usa la API pública de pypdf: una página temporal con solo ese bloque y los
    mismos recursos. Así se respetan ToUnicode, CID, etc.
    """
    tmp = PageObject.create_blank_page(width=1000, height=1000)
    if resources is not None:
        tmp[NameObject("/Resources")] = resources
    cs = ContentStream(None, reader_pdf)
    cs.operations = list(ops)
    # Ojo: replace_contents() en una página suelta pierde la decodificación de la
    # fuente (devuelve códigos crudos). Asignar un stream con los bytes sí funciona.
    stream = DecodedStreamObject()
    stream.set_data(cs.get_data())
    tmp[NameObject("/Contents")] = stream
    try:
        return tmp.extract_text() or ""
    except Exception:
        # Último recurso: bytes en latin-1
        out = []
        for operands, op in ops:
            if op in TEXT_OPS:
                for x in operands:
                    if isinstance(x, (bytes, str)):
                        out.append(x.decode("latin-1") if isinstance(x, bytes) else x)
                    elif isinstance(x, list):
                        out += [y.decode("latin-1") if isinstance(y, bytes) else str(y)
                                for y in x if isinstance(y, (bytes, str))]
        return "".join(out)


# --------------------------------------------------------------------------- filtrado de un content stream
class Stats(Counter):
    pass


def filter_ops(operations, resources, pdf, *, artifacts: bool, texts: list[str],
               contains: bool, images: set[str], stats: Stats, page_no: int,
               log: list) -> list:
    """Devuelve las operaciones sin las marcas de agua seleccionadas."""
    props = resolve(resources.get("/Properties")) if resources is not None else None
    xobjs = resolve(resources.get("/XObject")) if resources is not None else None
    needles = [norm(t) for t in texts if norm(t)]

    out: list = []
    i, n = 0, len(operations)
    while i < n:
        operands, op = operations[i]

        # 1-2. Bloques de contenido marcado como marca de agua (artefacto u OCG)
        if artifacts and op == b"BDC" and bdc_is_watermark(operands, props):
            depth, j = 1, i + 1
            while j < n and depth:
                o = operations[j][1]
                depth += o in (b"BDC", b"BMC")
                depth -= o == b"EMC"
                j += 1
            stats["bloques_marcados"] += 1
            log.append(f"p.{page_no}: bloque marcado {operands[0]} eliminado ({j - i} operaciones)")
            i = j
            continue

        # 4. Bloques de texto que coinciden con --text
        if needles and op == b"BT":
            j = i + 1
            while j < n and operations[j][1] != b"ET":
                j += 1
            block = operations[i:j + 1]
            if any(o in TEXT_OPS for _, o in block):
                t = norm(block_text(block, resources, pdf))
                hit = any((nd in t) if contains else
                          (t and t.replace(nd, "") == "") for nd in needles)
                if hit:
                    stats["bloques_texto"] += 1
                    log.append(f"p.{page_no}: texto «{t[:40]}» eliminado")
                    i = j + 1
                    continue

        # 5. Imágenes concretas
        if op == b"Do" and operands and str(operands[0]) in images:
            stats["imagenes"] += 1
            log.append(f"p.{page_no}: imagen {operands[0]} eliminada")
            i += 1
            continue

        out.append((operands, op))
        i += 1
    return out


def process_form_xobjects(resources, pdf, seen: set, **kw) -> None:
    """Aplica el filtrado dentro de Form XObjects (cabeceras de Word, sellos…)."""
    if resources is None:
        return
    xobjs = resolve(resources.get("/XObject"))
    if not isinstance(xobjs, DictionaryObject):
        return
    for name, ref in xobjs.items():
        xo = resolve(ref)
        key = getattr(ref, "idnum", id(xo))
        if key in seen or xo.get("/Subtype") != "/Form":
            continue
        seen.add(key)
        sub_res = resolve(xo.get("/Resources")) or resources
        cs = ContentStream(xo, pdf)
        before = len(cs.operations)
        new_ops = filter_ops(cs.operations, sub_res, pdf, **kw)
        if len(new_ops) != before:
            cs.operations = new_ops
            xo.set_data(cs.get_data())
        process_form_xobjects(sub_res, pdf, seen, **kw)


# --------------------------------------------------------------------------- analyze
def analyze(args) -> dict:
    reader = open_pdf(args.pdf, args.password)
    rep = {"archivo": args.pdf, "paginas": len(reader.pages), "cifrado": reader.is_encrypted,
           "capas_marca_agua": [], "artefactos_watermark": 0, "anotaciones": Counter(),
           "imagenes_repetidas": [], "texto_repetido": [], "texto_grande_o_girado": {},
           "posible_escaneado": False,
           "recomendacion": []}

    ocp = resolve(reader.trailer["/Root"].get("/OCProperties"))
    if ocp:
        for o in resolve(ocp.get("/OCGs", ArrayObject())):
            nm = str(resolve(o).get("/Name", ""))
            if WM_NAME_RE.search(nm):
                rep["capas_marca_agua"].append(nm)

    img_pages: dict[int, set] = defaultdict(set)
    img_names: dict[int, str] = {}
    line_pages: dict[str, set] = defaultdict(set)
    pages_without_text = 0

    for pno, page in enumerate(reader.pages, 1):
        res = resolve(page.get("/Resources"))
        for a in resolve(page.get("/Annots", ArrayObject())) or []:
            rep["anotaciones"][str(resolve(a).get("/Subtype"))] += 1
        try:
            contents = page.get_contents()
            cs = ContentStream(contents, reader) if contents is not None else None
        except Exception:
            cs = None
        props = resolve(res.get("/Properties")) if res else None
        if cs is not None:  # ContentStream es un dict: `if cs` sería False
            for operands, op in cs.operations:
                if op == b"BDC" and bdc_is_watermark(operands, props):
                    rep["artefactos_watermark"] += 1
        stack = [res]
        seen = set()
        while stack:
            r = stack.pop()
            xo = resolve(r.get("/XObject")) if r else None
            if not isinstance(xo, DictionaryObject):
                continue
            for name, ref in xo.items():
                o = resolve(ref)
                k = getattr(ref, "idnum", id(o))
                if k in seen:
                    continue
                seen.add(k)
                if o.get("/Subtype") == "/Image":
                    img_pages[k].add(pno)
                    img_names[k] = f"{name} ({o.get('/Width')}x{o.get('/Height')}px)"
                elif o.get("/Subtype") == "/Form":
                    stack.append(resolve(o.get("/Resources")))
        big: dict[tuple, list] = defaultdict(list)

        def visitor(txt, cm, tm, font, size):
            # Tamaño y giro efectivos = matriz de texto × matriz de transformación
            a = tm[0] * cm[0] + tm[1] * cm[2]
            b = tm[0] * cm[1] + tm[1] * cm[3]
            eff = abs(size or 0) * (a * a + b * b) ** 0.5
            ang = round(math.degrees(math.atan2(b, a)))
            if txt.strip() and (eff >= 36 or ang % 180 != 0):
                # Agrupa por (tamaño, giro): reconstruye marcas dibujadas letra a letra
                big[(round(eff), ang)].append("".join(txt.split()))

        text = page.extract_text(visitor_text=visitor) or ""
        for (eff, ang), parts in big.items():
            t = "".join(parts)[:80]
            rep["texto_grande_o_girado"].setdefault(
                t, {"paginas": [], "tam_pt": eff, "giro": ang})["paginas"].append(pno)
        if len(text.strip()) < 20:
            pages_without_text += 1
        for line in {l.strip() for l in text.splitlines() if 3 <= len(l.strip()) <= 60}:
            line_pages[line].add(pno)

    total = len(reader.pages)
    umbral = max(2, int(total * 0.8))
    if total > 1:
        rep["imagenes_repetidas"] = [img_names[k] for k, p in img_pages.items() if len(p) >= umbral]
        rep["texto_repetido"] = sorted([l for l, p in line_pages.items() if len(p) >= umbral],
                                       key=len)[:15]
    rep["posible_escaneado"] = pages_without_text == total and bool(img_pages)
    rep["anotaciones"] = dict(rep["anotaciones"])

    r = rep["recomendacion"]
    if rep["artefactos_watermark"] or rep["capas_marca_agua"]:
        r.append("Marca de agua estándar detectada: `remove` con las opciones por defecto.")
    if rep["anotaciones"].get("/Watermark"):
        r.append("Hay anotaciones /Watermark: se eliminan por defecto.")
    if rep["anotaciones"].get("/Stamp"):
        r.append("Hay sellos (/Stamp): añadir --stamps solo si son la marca de agua.")
    if rep["texto_grande_o_girado"]:
        ej = ", ".join(f'"{t}"' for t in list(rep["texto_grande_o_girado"])[:5])
        r.append(f"Texto grande o girado (típico de marca de agua): {ej}. "
                 "Usar --text con ese texto; el script compara sin espacios ni mayúsculas.")
    if rep["texto_repetido"]:
        r.append("Texto repetido en casi todas las páginas (cabeceras o marca de agua): "
                 "revisar la lista y usar --text \"…\" con el texto exacto de la marca.")
    if rep["imagenes_repetidas"]:
        r.append("Imagen repetida en casi todas las páginas: puede ser la marca o un logotipo "
                 "legítimo. Confirmar con `preview` antes de usar --repeated-images o --image.")
    if rep["posible_escaneado"]:
        r.append("Parece un PDF escaneado: la marca está dentro de la imagen y no puede "
                 "eliminarse sin alterar el documento.")
    if not r:
        r.append("No se ha encontrado ninguna marca de agua identificable.")
    return rep


# --------------------------------------------------------------------------- remove
def remove(args) -> dict:
    reader = open_pdf(args.pdf, args.password)
    writer = PdfWriter(clone_from=reader)
    stats, log = Stats(), []

    images: set[str] = set(args.image or [])
    if args.repeated_images:
        rep = analyze(argparse.Namespace(pdf=args.pdf, password=args.password))
        images |= {s.split(" ")[0] for s in rep["imagenes_repetidas"]}

    kw = dict(artifacts=not args.keep_artifacts, texts=args.text or [],
              contains=args.contains, images=images, stats=stats, log=log)
    seen_xobj: set = set()
    pages = set(parse_pages(args.pages, len(writer.pages)))

    for pno, page in enumerate(writer.pages, 1):
        if pno not in pages:
            continue
        res = resolve(page.get("/Resources"))
        # Atajo: si la página no contiene el texto, no se recorren sus bloques
        texts = kw["texts"]
        if texts:
            ptxt = norm(page.extract_text() or "")
            kw["texts"] = [t for t in texts if norm(t) in ptxt]
        if page.get_contents() is not None:
            cs = ContentStream(page.get_contents(), writer)
            before = len(cs.operations)
            new_ops = filter_ops(cs.operations, res, writer, page_no=pno, **kw)
            if len(new_ops) != before:
                cs.operations = new_ops
                page.replace_contents(cs)
        process_form_xobjects(res, writer, seen_xobj, page_no=pno, **kw)
        kw["texts"] = texts

        annots = page.get("/Annots")
        if annots is not None:
            drop = {"/Watermark"} | ({"/Stamp"} if args.stamps else set())
            keep = ArrayObject()
            for a in resolve(annots):
                if str(resolve(a).get("/Subtype")) in drop:
                    stats["anotaciones"] += 1
                    log.append(f"p.{pno}: anotación {resolve(a).get('/Subtype')} eliminada")
                else:
                    keep.append(a)
            page[NameObject("/Annots")] = keep

    # Ocultar capas de marca de agua por si alguna referencia sobrevive
    ocp = resolve(writer._root_object.get("/OCProperties"))
    if ocp and not args.keep_artifacts:
        wm = [o for o in resolve(ocp.get("/OCGs", ArrayObject()))
              if WM_NAME_RE.search(str(resolve(o).get("/Name", "")))]
        if wm:
            d = resolve(ocp.get("/D"))
            off = resolve(d.get("/OFF")) if d and d.get("/OFF") else ArrayObject()
            for o in wm:
                if o not in off:
                    off.append(o)
            if d is not None:
                d[NameObject("/OFF")] = off
            stats["capas_ocultadas"] += len(wm)

    try:
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    except TypeError:  # pypdf < 5
        writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "wb") as fh:
        writer.write(fh)

    # Verificación
    out_reader = PdfReader(args.output)
    before_txt = sum(len(p.extract_text() or "") for p in reader.pages)
    after_txt = sum(len(p.extract_text() or "") for p in out_reader.pages)
    result = {
        "entrada": args.pdf, "salida": args.output,
        "paginas": [len(reader.pages), len(out_reader.pages)],
        "eliminado": dict(stats), "caracteres_texto": [before_txt, after_txt],
        "detalle": log[:200],
    }
    if not stats:
        result["aviso"] = ("No se ha eliminado nada. Ejecuta `analyze` y prueba con --text, "
                           "--image o --stamps.")
    return result


# --------------------------------------------------------------------------- preview
def preview(args) -> dict:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        sys.exit("Falta pypdfium2: pip install pypdfium2")
    doc = pdfium.PdfDocument(args.pdf, password=args.password)
    out = Path(args.dir)
    out.mkdir(parents=True, exist_ok=True)
    files = []
    for pno in parse_pages(args.pages, len(doc)):
        img = doc[pno - 1].render(scale=args.scale).to_pil()
        f = out / f"{Path(args.pdf).stem}{args.tag}_p{pno}.png"
        img.save(f)
        files.append(str(f))
    return {"imagenes": files}


def parse_pages(spec: str | None, total: int) -> list[int]:
    if not spec:
        return list(range(1, total + 1))
    res = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        lo, hi = int(a), int(b) if b else int(a)
        res += [p for p in range(lo, hi + 1) if 1 <= p <= total]
    return res


# --------------------------------------------------------------------------- CLI
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="informe de candidatos")
    a.add_argument("pdf")
    a.add_argument("--password")

    r = sub.add_parser("remove", help="eliminar marcas de agua")
    r.add_argument("pdf")
    r.add_argument("-o", "--output", required=True)
    r.add_argument("--password")
    r.add_argument("--text", action="append",
                   help="texto de la marca (repetible). Por defecto el bloque debe contener SOLO ese texto")
    r.add_argument("--contains", action="store_true",
                   help="eliminar bloques que CONTENGAN el texto (más agresivo)")
    r.add_argument("--image", action="append", help="nombre de recurso de imagen, p. ej. /Im3")
    r.add_argument("--repeated-images", action="store_true",
                   help="eliminar imágenes presentes en ≥80 %% de las páginas")
    r.add_argument("--stamps", action="store_true", help="eliminar también anotaciones /Stamp")
    r.add_argument("--keep-artifacts", action="store_true",
                   help="no tocar artefactos /Watermark ni capas de marca de agua")
    r.add_argument("--pages", help="páginas a procesar, p. ej. 1-3,7")

    p = sub.add_parser("preview", help="renderizar páginas a PNG")
    p.add_argument("pdf")
    p.add_argument("-d", "--dir", required=True)
    p.add_argument("-p", "--pages", default="1")
    p.add_argument("--scale", type=float, default=1.5)
    p.add_argument("--tag", default="", help="sufijo del nombre, p. ej. _antes / _despues")
    p.add_argument("--password")

    args = ap.parse_args(argv)
    fn = {"analyze": analyze, "remove": remove, "preview": preview}[args.cmd]
    print(json.dumps(fn(args), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
