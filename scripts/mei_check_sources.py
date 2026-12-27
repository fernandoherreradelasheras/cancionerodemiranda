#!/usr/bin/env python3
"""
mei_check_sources.py

Comprueba que las fuentes que declara el <sourceDesc> de un tono son las que
muestran sus imágenes del facsímil (GUIDELINES §1.2, §1.3 y §9).

El librete de cada imagen se deduce de su ruta: `S1` es 4802/1, `S2` 4802/2,
`T` L122, `G` 4803, y en `others` lo dice el comienzo del nombre del fichero
(tabla OTHERS). Con eso se comprueba:

  tonos.json
    * que la fuente de cada imagen de `facsimileItems` está en el <sourceDesc>;
    * que `part` nombra un <perfRes> del tono y que su @source incluye esa
      fuente;
    * que el fichero de la imagen existe.

  MEI
    * que el @xml:id de cada <source> coincide con sus siglas RISM y su
      signatura, y el <title> de cada librete con el que le corresponde;
    * que todo @source remite a una fuente declarada, y que ninguna voz sin
      type="lost" carece de él;
    * que cada librete del cancionero declarado (type="principal") tiene al
      menos una imagen;
    * que las imágenes de <facsimile> son las mismas de `facsimileItems`, con
      el mismo nombre;
    * que cada nota enlazada con @facs lo está con una imagen de la fuente de
      su voz o, dentro de un <lem> o un <rdg>, de la fuente de esa lectura.

Con --verbose se listan también, sin contarlos como problemas, las fuentes
complementarias sin imágenes (no siempre las hay), las imágenes de LACUNAE y las
imágenes cuya «página N» no es el número del fichero.

Uso:
    python scripts/mei_check_sources.py                 # todos los tonos
    python scripts/mei_check_sources.py 66 tonos/70/70_*.mei
    python scripts/mei_check_sources.py --staged        # lo que va al commit
    python scripts/mei_check_sources.py --quiet ...     # solo el estado

Con --staged se lee el contenido del índice de git, no el del disco, y se
revisan los tonos cuyo MEI va a cambiar, o todos si cambia tonos.json o este
script.

Estado de salida:
    0  sin problemas
    1  algún problema encontrado
    2  algún archivo no se pudo analizar
"""

from collections import Counter
from pathlib import Path
import argparse
import json
import re
import subprocess
import sys

from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
CONFIG = "tonos/tonos.json"
IMAGES = "facsimil-images"
NS = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"

# Carpeta de la imagen -> fuente.
FOLDERS = {
    "S1": "P-Ln_MM4802-1",
    "S2": "P-Ln_MM4802-2",
    "T": "P-Lant_PT-TT-MUS-L122",
    "G": "P-Ln_MM4803",
}

# Comienzo del nombre de las imágenes de others/ -> fuente.
OTHERS = {
    "CPMHL-10-": "P-La_47-VI-10",
    "CPMHL-11-": "P-La_47-VI-11",
    "CPMHL-12-": "P-La_47-VI-12",
    "CPMHL-13-": "P-La_47-VI-13",
    "D-Mbs Mus.ms. 2882 ": "D-Mbs_Mus-ms-2882",
    "P-Cug MM 234 ": "P-Cug_MM234",
    "P-Evc Cód. CLI 1-1 d n1 ": "P-EVc_Ms-CLI-1-1-d-1",
}

# Imágenes que enseñan que falta el folio: no transmiten la voz, así que su
# fuente no se declara ni hay notas enlazadas con ellas.
LACUNAE = {
    ("55", "S1/image-094.jpg"),
    ("55", "S1/image-095.jpg"),
}

# Lo que dice entre paréntesis el <title> de cada librete.
BOOKS = {
    "P-Ln_MM4802-1": "Superius primus a 4",
    "P-Ln_MM4802-2": "Superius secundus a 4",
    "P-Lant_PT-TT-MUS-L122": "Tenor a 4",
    "P-Ln_MM4803": "Guião a 4",
    "P-La_47-VI-10": "Guião a 4",
    "P-La_47-VI-11": "Tiple 1º a 4",
    "P-La_47-VI-12": "Tiple 2º a 4",
    "P-La_47-VI-13": "Tenor a 4",
}


class Unreadable(Exception):
    pass


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True,
                          capture_output=True).stdout


class Disk:
    """Lee los ficheros del directorio de trabajo."""

    def read(self, rel):
        try:
            return (ROOT / rel).read_bytes()
        except OSError as e:
            raise Unreadable(f"no se puede leer {rel}: {e.strerror}")

    def exists(self, rel):
        return (ROOT / rel).is_file()


class Index:
    """Lee los ficheros del índice de git: lo que va a entrar en el commit."""

    def __init__(self):
        self.files = set(git("ls-files", "-z").decode().split("\0"))

    def read(self, rel):
        if rel not in self.files:
            raise Unreadable(f"{rel} no está en el índice de git")
        return git("cat-file", "blob", f":{rel}")

    def exists(self, rel):
        return rel in self.files


def source_of_image(file):
    """Fuente de una imagen según su ruta, o None si no se conoce."""
    folder, _, name = file.rpartition("/")
    if folder == "others":
        return next((s for start, s in OTHERS.items() if name.startswith(start)), None)
    return FOLDERS.get(folder)


def refs(el):
    """Los identificadores a los que remite @source."""
    return [t.lstrip("#") for t in (el.get("source") or "").split()]


def text_of(el):
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def squash(s):
    """Siglas sin signos ni «nº», para comparar el xml:id con la signatura."""
    return re.sub(r"[^0-9a-z]", "", re.sub(r"n[º°]", "", s.lower()))


def check_header(root, problems):
    """Comprueba <source> y <perfRes>; devuelve (fuentes, voces)."""
    sources = {}
    for src in root.iterfind(f".//{NS}sourceDesc/{NS}source"):
        sid = src.get(XML_ID)
        if sid is None:
            problems.append("hay un <source> sin xml:id en el <sourceDesc>")
            continue
        sources[sid] = src
        if src.get("label") != "manuscript":
            continue
        rism = text_of(src.find(f".//{NS}identifier[@auth='RISM']"))
        shelf = text_of(src.find(f".//{NS}identifier[@type='shelfmark']"))
        if squash(sid) != squash(rism + shelf):
            problems.append(f"la fuente {sid} lleva la signatura «{rism} {shelf}»")
        title = text_of(src.find(f".//{NS}title"))
        if sid in BOOKS and not title.endswith(f"({BOOKS[sid]})"):
            problems.append(f"la fuente {sid} se titula «{title}», y es el librete "
                            f"«{BOOKS[sid]}»")

    parts = {}
    for part in root.iterfind(f".//{NS}perfResList//{NS}perfRes"):
        parts[part.get(XML_ID)] = part
        if part.get("type") != "lost" and not refs(part):
            problems.append(f"la voz «{text_of(part)}» no dice su fuente (@source)")

    dangling = Counter((r, etree.QName(el).localname)
                       for el in root.iter(f"{NS}*") for r in refs(el)
                       if r not in sources)
    for (ref, tag), n in dangling.items():
        times = f" ({n} veces)" if n > 1 else ""
        problems.append(f"<{tag}> remite a la fuente «{ref}», que no está en el "
                        f"<sourceDesc>{times}")
    return sources, parts


def check_items(items, lacunae, sources, parts, tree, problems, notices):
    """Comprueba las imágenes de tonos.json; devuelve las fuentes que muestran."""
    shown = set()
    for item in items:
        file, name = item["file"], item["name"]
        if not tree.exists(f"{IMAGES}/{file}"):
            problems.append(f"no existe la imagen {file} («{name}»)")
        page = re.search(r"página (\d+)", name)
        image = re.search(r"(\d+)\.jpg$", file)
        if page and image and int(page[1]) != int(image[1]):
            notices.append(f"la imagen {file} se llama «{name}»")

        sid = source_of_image(file)
        if sid is None:
            problems.append(f"no se sabe de qué fuente es la imagen {file}: "
                            f"añadirla a OTHERS en {Path(__file__).name}")
            continue
        if file in lacunae and item.get("part") in parts:
            notices.append(f"la imagen {file} muestra un folio perdido de {sid}")
            continue
        shown.add(sid)
        if sid not in sources:
            problems.append(f"la imagen {file} es de {sid}, que no está en el "
                            f"<sourceDesc>")
        part = item.get("part")
        if part not in parts:
            problems.append(f"la imagen {file} se asigna a «{part}», que no es "
                            f"ninguna voz del tono")
        elif sid not in refs(parts[part]):
            declared = " ".join(refs(parts[part])) or "ninguna"
            problems.append(f"la imagen {file} es de {sid}, pero la voz "
                            f"«{text_of(parts[part])}» declara {declared}")
    return shown


def check_facsimile(root, items, lacunae, parts, problems):
    """Comprueba <facsimile> contra tonos.json y los @facs contra las voces."""
    names = {i["file"]: i["name"] for i in items}
    zones, seen = {}, set()
    for surface in root.iterfind(f".//{NS}facsimile//{NS}surface"):
        graphic = surface.find(f"{NS}graphic")
        file = graphic.get("target") if graphic is not None else None
        label = surface.get("label")
        if file is None:
            problems.append(f"la <surface> «{label}» no tiene imagen")
            continue
        seen.add(file)
        if file not in names:
            problems.append(f"la imagen {file} está en <facsimile> y no en tonos.json")
        elif label != names[file]:
            problems.append(f"la imagen {file} se llama «{label}» en <facsimile> y "
                            f"«{names[file]}» en tonos.json")
        for zone in surface.iterfind(f"{NS}zone"):
            zones[zone.get(XML_ID)] = file
    if seen:
        for file in sorted(names.keys() - seen - lacunae):
            problems.append(f"la imagen {file} está en tonos.json y no en <facsimile>")

    wrong = {}
    for mdiv in root.iterfind(f".//{NS}mdiv"):
        decls = {d.get("n"): (d.get("decls") or "").lstrip("#")
                 for d in mdiv.iter(f"{NS}staffDef") if d.get("decls")}
        for el in mdiv.iterfind(f".//{NS}staff//*[@facs]"):
            staff = reading = None
            for up in el.iterancestors():
                tag = etree.QName(up).localname
                if tag in ("lem", "rdg") and reading is None and up.get("source"):
                    reading = up
                elif tag == "staff":
                    staff = up
                    break
            part = parts.get(decls.get(staff.get("n")))
            allowed = refs(reading) if reading is not None else (
                refs(part) if part is not None else [])
            who = text_of(part) if part is not None else f"pentagrama {staff.get('n')}"
            measure = next(staff.iterancestors(f"{NS}measure"), None)
            n = measure.get("n") if measure is not None else "?"
            for ref in el.get("facs").split():
                file = zones.get(ref.lstrip("#"))
                if file is None:
                    key = (who, "una zona que no existe", "")
                elif source_of_image(file) in allowed:
                    continue
                else:
                    kind = "su lectura" if reading is not None else "su voz"
                    key = (who, f"la imagen {file}",
                           f", y {kind} es de {' '.join(allowed) or 'ninguna fuente'}")
                wrong.setdefault(key, []).append(n)
    for (who, what, why), where in wrong.items():
        bars = list(dict.fromkeys(where))
        cc = ("c. " if len(bars) == 1 else "cc. ") + ", ".join(bars[:8])
        cc += "…" if len(bars) > 8 else ""
        problems.append(f"{who}, {cc}: {len(where)} "
                        f"nota{'s' * (len(where) > 1)} con @facs a {what}{why}")


def check(score, tree):
    """Devuelve (problemas, avisos) de un tono de tonos.json."""
    problems, notices = [], []
    rel = f"tonos/{score['path']}/{score['meiFile']}"
    try:
        root = etree.fromstring(tree.read(rel))
    except etree.XMLSyntaxError as e:
        raise Unreadable(f"{rel}: {e}")
    items = score.get("facsimileItems", [])
    lacunae = {file for path, file in LACUNAE if path == score["path"]}

    sources, parts = check_header(root, problems)
    shown = check_items(items, lacunae, sources, parts, tree, problems, notices)
    check_facsimile(root, items, lacunae, parts, problems)
    for sid, src in sources.items():
        if src.get("label") != "manuscript" or sid in shown:
            continue
        if src.get("type") == "principal":
            problems.append(f"la fuente {sid} no tiene ninguna imagen")
        else:
            notices.append(f"la fuente complementaria {sid} no tiene imágenes")
    return problems, notices


def select(scores, args):
    """Los tonos que hay que revisar."""
    if args.staged:
        staged = set(git("diff", "--cached", "--name-only", "-z").decode().split("\0"))
        if staged & {CONFIG, "scripts/mei_check_sources.py"}:
            return scores
        return [s for s in scores if f"tonos/{s['path']}/{s['meiFile']}" in staged]
    if not args.tonos:
        return scores
    chosen = []
    for arg in args.tonos:
        hits = [s for s in scores if s["path"] == arg.zfill(2)
                or s["meiFile"] == Path(arg).name]
        if not hits:
            raise Unreadable(f"«{arg}» no es ningún tono de {CONFIG}")
        chosen += hits
    return chosen


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().split("\n\n")[1])
    ap.add_argument("tonos", nargs="*", help="números de tono o ficheros MEI")
    ap.add_argument("--staged", action="store_true",
                    help="revisa el contenido del índice de git")
    ap.add_argument("--quiet", action="store_true", help="solo el estado de salida")
    ap.add_argument("--verbose", action="store_true",
                    help="lista también los avisos que no son problemas")
    args = ap.parse_args()

    status = 0
    try:
        tree = Index() if args.staged else Disk()
        scores = select(json.loads(tree.read(CONFIG))["scores"], args)
    except (Unreadable, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    for score in scores:
        try:
            problems, notices = check(score, tree)
        except Unreadable as e:
            print(f"error: {e}", file=sys.stderr)
            status = 2
            continue
        if problems:
            status = max(status, 1)
        lines = problems + (notices if args.verbose else [])
        if lines and not args.quiet:
            print(f"tono {int(score['path'])}: {score['meiFile']}")
            for line in lines:
                print(f"  - {line}")
    return status


if __name__ == "__main__":
    sys.exit(main())
