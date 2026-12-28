#!/usr/bin/env python3

import os
import sys
import json
import argparse
import hashlib
import glob
import tempfile
import subprocess
import shutil
import re
import pymupdf
import unicodedata
import contextlib
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
from lxml import etree as ET
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum, auto
from pylatex.utils import escape_latex

import coplas_overlay as overlay
import poem_from_mei

class EditionType(StrEnum):
    PERFORMER = auto()
    SCHOLAR = auto()


# Constants
MEI_NS = 'http://www.music-encoding.org/ns/mei'
NSMAP = {"mei" : MEI_NS}
MUSE = "MuseScore-Studio.AppImage"
PRE_RELEASE = 1
WEB_URL = "https://cdm.humanoydivino.com"
BASE_URL = "https://raw.githubusercontent.com/fernandoherreradelasheras/cancionerodemiranda/main/tonos"
# Default LaTeX engine. LuaLaTeX (UTF-8 native, fontspec/unicode-math) replaces
# pdflatex; the preambles stay engine-aware via iftex, so --engine pdflatex still
# works as a fallback.
LATEX_RENDERED = "lualatex"
FACSIMILE_RESIZE = "50"
# How many LaTeX error blocks to surface before truncating (see parse_latex_log)
MAX_LATEX_ERRORS = 8

# Repository layout. This script lives in pdf-generation/, with its LaTeX, XSLT
# and helper-script assets alongside it. Data (tonos/, output/, facsimil-images/)
# and the shared scripts/ dir are still resolved relative to the repo root, i.e.
# the CWD the pipeline must be run from (`python pdf-generation/generate-pdfs.py`).
BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
LATEX_DIR = BASE_DIR / "latex"
XSLT_DIR = BASE_DIR / "xslt"
PIPELINE_SCRIPTS_DIR = BASE_DIR / "scripts"
sys.path.append(str(PIPELINE_SCRIPTS_DIR))
from kdp_preflight import ink_box  # noqa: E402  (the KDP score placement measures what the preflight checks)
from strip_placeholders import strip_placeholders, with_alto_notice, reconstructed_voices  # noqa: E402  (the PDFs print only finished text)

# Size of the music (Verovio's --unit) of the tonos without a "meiUnit" of their
# own in tonos.json. At 8 many tonos with all their coplas underlaid miss a second
# system per page by very little: 7.75 saves some 40 pages in each book.
DEFAULT_MEI_UNIT = 7.75

# Verovio engraving options, fixed for the whole cancionero (unit and scale are
# per-tono). Reference: https://book.verovio.org/toolkit-reference/toolkit-options.html
VEROVIO_OPTIONS = {
    "multi-rest-style": "auto",
    "mnum-interval": "0",
    "page-margin-left": "150",
    "page-margin-right": "150",
    "page-margin-top": "50",
    # Room at the foot of the page for the page number LaTeX prints over the
    # score (pagestyle 'score'), clear of the scholar edition's footnotes.
    "page-margin-bottom": "130",
    "bottom-margin-header": "8",   # a stray duplicate '2.5' used to precede (and be overridden by) this
    "top-margin-pg-footer": "4",
    "lyric-height-factor": "1.2",
    "lyric-top-min-margin": "2.5",
    "lyric-line-thickness": "0.2",
    # Only the figures of the guion are <harm>: clear of the stems, which reach
    # them now that they are centred under the notehead (figured_bass_css).
    "top-margin-harm": "2.5",
    "header": "auto",
    "footer": "encoded",
    "breaks": "smart",
    "breaks-smart-sb": "0.02",
    "condense": "none",
    "min-last-justification": "0.2",
    "svg-additional-attribute": "rend@type",
}
# Value-less verovio flags.
VEROVIO_FLAGS = ["--mdiv-all", "-a", "--mm-output", "--no-justification",
                 "--scale-to-page-size", "--justify-vertically"]
# Spreading the systems over the full page height is right when the page is only
# music. The scholar edition also carries the reserved <pgFoot> block, and a page
# left with one system then has it stretched across the whole free height instead
# of the footnotes taking that room, so it is engraved unjustified.
VEROVIO_FLAGS_MUSIC_ONLY = []

# Where the score pages may put ink in the KDP print layout (mm from each edge).
# Verovio's own margins can't guarantee it: they are the same on both sides of
# the spread, and a system that doesn't fit runs past the right one. The inner
# margin is KDP's largest (0.875in, 701-828 pages) plus a little, so it holds
# whatever the final page count; the bottom one clears the page number.
KDP_SCORE_MARGINS = {"inner": 23.0, "outer": 8.0, "top": 8.0, "bottom": 15.0}

# Incremental builds: manifest file and the shared assets whose contents affect
# every tono's output (a change to any of them invalidates all cached builds).
# tonos/index.json is deliberately not here: it holds one entry per tono, and
# each entry goes into that tono's own fingerprint (see compute_job_fingerprint),
# so editing one tono's entry rebuilds that tono instead of all 77.
BUILD_MANIFEST = "output/.build-manifest.json"
SHARED_ASSETS = [
    "pdf-generation/generate-pdfs.py", "pdf-generation/coplas_overlay.py",
    "pdf-generation/poem_from_mei.py",
    "pdf-generation/latex/header.tex", "pdf-generation/latex/iberianpolyphony.sty",
    "pdf-generation/latex/acerca.tex", "pdf-generation/latex/acerca-cita.tex",
    "pdf-generation/latex/criterios-musicales-performer.tex",
    "pdf-generation/latex/criterios-musicales-scholar.tex",
    "pdf-generation/xslt/pgHead.xsl", "pdf-generation/xslt/coplas-placeholder.xsl",
    "pdf-generation/scripts/extract_comments_from_mei.py",
    "pdf-generation/scripts/mei_annotations.py",
    "pdf-generation/scripts/expand_annots.py", "pdf-generation/scripts/footnote_wrap.py",
    "pdf-generation/scripts/annotate_svg.py", "pdf-generation/scripts/kdp_preflight.py",
    "pdf-generation/scripts/strip_placeholders.py",
    "scripts/normalize_ficta.py",
    # The MEI Basic derivative is embedded in the PDF, so its generator counts.
    "scripts/simplify_to_mei_basic.py", "scripts/mei_resolve_editorial.py",
]

# Dependencies checked by --doctor / the preflight (see run_doctor).
# XSLT runs in-process via lxml/libxslt; PDF page overlay + MEI embedding use
# PyMuPDF — so neither xsltproc/java/Saxon nor pdftk are needed.
REQUIRED_TOOLS = ["verovio", "svgs2pdf", LATEX_RENDERED, "pandoc",
                  "magick", "git"]
REQUIRED_PYTHON = ["lxml", "pymupdf", "pylatex"]

@dataclass
class Config:
    """Run-scoped configuration, populated in main(). Groups what used to be
    scattered module globals so functions read a single source of truth."""
    tmp_dir: str = ""
    debug: bool = True
    latex_engine: str = LATEX_RENDERED
    facsimile_resize: str = FACSIMILE_RESIZE
    pre_release: bool = bool(PRE_RELEASE)
    base_url: str = BASE_URL
    with_facsimile: bool = True
    # Print layout for Amazon KDP (books only): gutter margins, black links,
    # full-resolution facsimiles (see --kdp).
    kdp: bool = False
    # Whole-book build (--book): no per-page license footers, on text or score
    # pages; the license goes once on the credits page.
    book: bool = False
    isbn: str = ""
    jobs: int = 0  # tonos built in parallel (see resolve_worker_count)

    @property
    def debug_log(self):
        return os.path.join(self.tmp_dir, "debug.log") if self.tmp_dir else None


CONFIG = Config()


class CommandError(Exception):
    """An external command exited with a non-zero status."""
    def __init__(self, cmd, returncode, output):
        self.cmd = cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)
        self.returncode = returncode
        self.output = output or ""
        tail = "\n".join(self.output.strip().splitlines()[-15:])
        super().__init__(f"Command failed (exit {returncode}): {self.cmd}"
                         + (f"\n{tail}" if tail else ""))


class LatexError(Exception):
    """A LaTeX run failed; carries the parsed, human-readable error excerpt."""
    def __init__(self, tex_file, log_path, errors, returncode, output_tail=""):
        self.tex_file = tex_file
        self.log_path = log_path
        self.errors = errors
        self.returncode = returncode
        if errors:
            detail = "\n\n".join(errors[:MAX_LATEX_ERRORS])
            if len(errors) > MAX_LATEX_ERRORS:
                detail += f"\n\n... y {len(errors) - MAX_LATEX_ERRORS} error(es) más"
        elif output_tail:
            # A crash (Lua error, image library, signal) aborts the engine before
            # it flushes the .log; what it said is only on the console.
            detail = ("(el log no recoge el error; últimas líneas de la salida del motor)\n"
                      + output_tail)
        else:
            detail = "(no se identificaron líneas de error; revisar el log completo)"
        super().__init__(f"LaTeX falló en {tex_file} (exit {returncode}). "
                         f"Log completo: {log_path}\n{detail}")


def parse_latex_log(log_path):
    """Extract the meaningful error blocks from a (huge) LaTeX .log file.

    Relies on pdflatex being run with -file-line-error, so errors appear as
    './file.tex:NN: message' or as '! message', each followed by a few lines of
    context up to the 'l.NN ...' source line.
    """
    p = Path(log_path)
    if not p.exists():
        return []
    lines = p.read_text(errors="replace").splitlines()
    errors = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        is_error = line.startswith('! ') or re.match(r'^\.?/?.+?\.\w+:\d+: ', line)
        if is_error:
            block = [line.rstrip()]
            j = i + 1
            while j < n and (j - i) <= 6:
                block.append(lines[j].rstrip())
                if lines[j].startswith('l.'):
                    break
                j += 1
            errors.append("\n".join(b for b in block if b))
            i = j + 1
        else:
            i += 1
    return errors

ET.register_namespace("mei", MEI_NS)


def log(message):
    """Append a message to the run's debug.log (no-op until CONFIG.tmp_dir set)."""
    path = CONFIG.debug_log
    if path:
        with open(path, "a") as f:
            f.write(f"{message}\n")


# Currently verovio has a bug that results on overflowing page
# contents when you have two consecutive div elements.
def workaround_verovio_2divs_bug(mei_file):
    tree = ET.parse(mei_file)
    root = tree.getroot()
    divs = root.xpath('//mei:section/mei:div', namespaces=NSMAP)

    for div in divs:
        parent = div.getparent()
        parentPrev = parent.getprevious()
        parentPrevChild = parentPrev.getchildren()[0]
        if parentPrev.tag == f"{{{MEI_NS}}}section" and parentPrevChild.tag == f"{{{MEI_NS}}}div":
            child = div.getchildren()[0]
            parentPrevChild.append(deepcopy(child))
            parent.getparent().remove(parent)

    f = open(mei_file, 'wb')
    f.write(ET.tostring(root, pretty_print=True,  encoding="utf-8"))
    f.close()


def get_entries_from_mei(mei_file):
    tree = ET.parse(mei_file)
    root = tree.getroot()
    composerNode = root.xpath('//mei:composer/mei:persName', namespaces=NSMAP)
    lyricistNode = root.xpath('//mei:lyricist/mei:persName', namespaces=NSMAP)

    composer = composerNode[0].text if len(composerNode) > 0 else "Anónimo"
    lyricist = lyricistNode[0].text if len(lyricistNode) > 0 else "Anónimo"

    return composer, lyricist




class Latex:
    """Tiny accumulator for building LaTeX source, so the code reads as a
    sequence of statements instead of `str = str + ...` soup."""

    def __init__(self):
        self._parts = []

    def raw(self, text):
        """Append text verbatim (the caller controls its newlines)."""
        self._parts.append(text)
        return self

    def line(self, text=""):
        self._parts.append(text + "\n")
        return self

    def section(self, title, centered=True):
        body = f"\\centering\\LARGE{{{title}}}" if centered else title
        return self.line(f"\\section*{{{body}}}")

    def subsection(self, title):
        return self.line(f"\\subsection*{{{title}}}")

    def input(self, name):
        return self.line(f"\\input{{{name}}}")

    def __str__(self):
        return "".join(self._parts)


def resized_image(directory, file):
    """Path of the facsimile scaled to CONFIG.facsimile_resize, creating it if needed."""
    orig_path = f'{directory}/{file}'
    resize = CONFIG.facsimile_resize
    resized_path = orig_path if resize == "100" else f'{orig_path}_{resize}.jpg'
    if not Path(resized_path).is_file():
        print(f'Resizing image {orig_path} {resize}%')
        # Written aside and renamed: tonos built in parallel may share a folio.
        partial = f'{resized_path}.{os.getpid()}.jpg'
        run(['magick', orig_path, '-resize', f'{resize}%', partial])
        os.replace(partial, resized_path)
    return resized_path


def add_image(directory, file, caption, title=None):
    """Generate LaTeX code for including an image"""

    resized_path = resized_image(directory, file)

    lines = ["\\begin{figure}[p]"]

    if title:
        lines.append(f"\\section*{{\\centering\\LARGE{{{title}}}}}")

    lines.extend([
        f"\\caption{{{caption}}}",
        "\\makebox[\\linewidth]{",
        f"\\includegraphics[width=0.95\\linewidth]{{{resized_path}}}",
        "}",
        "\\end{figure}"
    ])
    return "\n".join(lines)

def format_titles(n, title, music, text):
    """Generate title definitions"""
    ordinal = f"{int(n)}º"
    return (f"\\def\\mytitle{{\\centering \\LARGE Tono {ordinal}: {title} \\\\}}\n"
            f"\\def\\mymusic{{{music}}}\n"
            f"\\def\\mytext{{{text}}}\n")

def get_version_from_git(files):
    """Get version based on git revision count"""
    try:
        cmd = ["git", "rev-list", "--count", "main", "--"] + files
        rev_count = subprocess.check_output(cmd).decode().strip()
        return rev_count
    except subprocess.CalledProcessError:
        return 0


def _cmd_str(cmd):
    return cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)


def render_latex(dir, file):
    # nonstopmode + file-line-error give parseable diagnostics; batchmode hid them.
    # Don't decode stdout: pdflatex echoes source bytes that aren't valid UTF-8;
    # diagnostics are read from the .log (with errors="replace") instead.
    cmd = [CONFIG.latex_engine, "-interaction=nonstopmode", "-file-line-error",
           f"-output-directory={dir}", f"{dir}/{file}"]
    # The shared preamble (header.tex, iberianpolyphony.sty, acerca.tex,
    # criterios-*.tex, manuscript_background.png) lives in pdf-generation/latex/,
    # while values.tex is written into the output dir; TEXINPUTS lets kpathsea
    # find both by basename (trailing '//' = recurse, trailing ':' = defaults).
    env = dict(os.environ)
    env["TEXINPUTS"] = f"{LATEX_DIR}//:" + env.get("TEXINPUTS", "")
    log(f"$ {_cmd_str(cmd)}")
    result = subprocess.run(cmd, capture_output=True, env=env)
    if result.returncode != 0:
        log_path = os.path.join(dir, Path(file).stem + ".log")
        output = (result.stdout + result.stderr).decode("utf-8", "replace")
        output_path = os.path.join(dir, Path(file).stem + ".console")
        Path(output_path).write_text(output)
        tail = "\n".join(output.splitlines()[-30:])
        tail += f"\n(salida completa: {output_path})"
        raise LatexError(file, log_path, parse_latex_log(log_path), result.returncode, tail)


def run(cmd, cwd=None, input_text=None):
    # Single command runner: always a list/str of args, captures both streams,
    # logs the invocation and its output to debug.log, decodes leniently
    # (some tools emit non-UTF-8), and raises a uniform CommandError on failure.
    # input_text, if given, is fed to the command's stdin (e.g. pandoc).
    log(f"$ {_cmd_str(cmd)}")
    result = subprocess.run(cmd, capture_output=True, cwd=cwd,
                            input=input_text.encode() if input_text is not None else None)
    out = (result.stdout or b"").decode("utf-8", "replace")
    err = (result.stderr or b"").decode("utf-8", "replace")
    if out:
        log(out)
    if err:
        log(err)
    if result.returncode != 0:
        raise CommandError(cmd, result.returncode, out + err)
    out = out.strip()
    if out:
        print(out)
    return out



def format_version(version):
    return f"\\def\\myversion{{0.{version}}}\n"

def format_edition(buildType):
    if buildType == EditionType.PERFORMER:
        return  "\\def\\myedition{Edición para intérpretes}\n"
    elif buildType == EditionType.SCHOLAR:
        return  "\\def\\myedition{Edición musicológica}\n"


# Edition phases from tonos/index.json (see scripts/build_index.py), split into
# the two status lines of the prerelease cover.
TEXT_PHASES = {'text': 'transcripción', 'text_review': 'revisión'}
MUSIC_PHASES = {
    'music': 'transcripción',
    'music_review': 'revisión de la transcripción',
    'voice': 'reconstrucción de la voz perdida',
    'voice_review': 'revisión de la voz reconstruida',
    'guion': 'reconstrucción del guion',
    'guion_review': 'revisión del guion',
    'full_review': 'revisión musical completa',
    'external_review': 'revisión externa',
}


def phases_summary(phases, labels):
    """«en curso: …; pendiente: …» for the phases that are not done yet."""
    groups = [(state, [label for key, label in labels.items() if phases.get(key, 'pending') == state])
              for state in ('in_progress', 'pending')]
    parts = [f"{'en curso' if state == 'in_progress' else 'pendiente'}: {', '.join(names)}"
             for state, names in groups if names]
    return '; '.join(parts) or 'completo'


def format_status(data):
    phases = data['phases']
    out = (f"\\def\\mystatustext{{{phases_summary(phases, TEXT_PHASES)}}}\n"
           f"\\def\\mystatusmusic{{{phases_summary(phases, MUSIC_PHASES)}}}\n")
    # Stamp a "draft" watermark until every phase that applies is done.
    if not data['complete']:
        out += "\\DraftwatermarkOptions{stamp=true}\n"
    return out


def get_facsimil(items):
    return "".join(add_image("facsimil-images", item['file'], item['name']) for item in items)


def format_init():
    return ("\\documentclass[12pt, a4paper, twoside,hidelinks]{article}\n"
            "\\usepackage{iberianpolyphony}\n"
            "\\addcovermanuscriptbackground\n"
            "\\input{header.tex}\n"
            "\\begin{document}\n"
            "\\customtitlepage{\\mytitle}\n")


def render_stanzas_tex(stanzas):
    """A block's stanzas as verse lines (blank line -> '!' between stanzas)."""
    result = []
    for i, stanza in enumerate(stanzas):
        if i > 0:
            result.append('!')
        for verse in stanza.lines:
            result.append(" ")
            result.append(f"{escape_latex(verse.strip())} \\\\")
    return "\n".join(result)


def notes_to_markdown(notes):
    """Format the poem's text notes as markdown for pandoc: `**N** text`, one per
    line joined by a hard break; a note with no number (source-wide) is bare.
    Returns None when there are no notes."""
    if not notes:
        return None

    def line(display, text):
        if display is None:
            return text
        sep = '' if text.startswith(':') else ' '   # reproduce **N**: vs **N** ...
        return f'**{display}**{sep}{text}'

    return '\\\n'.join(line(d, t) for d, t in notes) + '\n'


def format_text_part(poem, out_dir):
    tex = Latex()
    tex.section("Texto poético")
    tex.raw("\\begingroup\n\\centering\n\\Large\n\\itshape\n"
            "\\settowidth{\\versewidth}{xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx}\n"
            "\\setlength{\\vrightskip}{-3em}\n"
            "\\begin{verse}[\\versewidth]\n\\poemlines{5}\n")

    print('Building LaTeX code for the text edition')
    blocks = poem.blocks if poem else []
    for block in blocks:
        # Add a heading only when there is more than one section.
        if len(blocks) > 1:
            tex.line(f"\\flagverse{{\\textnormal{{{block.heading}}}}}")
        tex.raw(render_stanzas_tex(block.stanzas))

    tex.line("\\poemlines{0}").line("\\end{verse}").line("\\endgroup")

    comments_md = notes_to_markdown(poem.notes if poem else [])
    if comments_md:
        out = f'{out_dir}/text_comments.tex'
        run(['pandoc', '-o', out], input_text=comments_md)
        tex.subsection("Notas al texto poético").line("\\noindent").input(out)

    return str(tex)


def generate_audio_link(data, buildType):
    if 'audioFiles' not in data or len(data['audioFiles']) < 1 or 'file' not in data['audioFiles'][0]:
        return ''

    url = f"{CONFIG.base_url}/{data['path']}/{data['audioFiles'][0]['file']}"

    tex = Latex()
    tex.subsection("Recursos online").line("\\noindent")
    tex.line("Interpretación de audio generada por software disponible en:").line()
    tex.line("\\begin{center}")
    tex.line("\\setlength{\\fboxsep}{10pt}")
    tex.line(f"\\fbox{{\\hypersetup{{urlcolor=black}}{{\\qrcode[hyperlink,height=2.5cm]{{{url}}}}}}}")
    tex.line("\\end{center}")
    return str(tex)



def generate_music_comments_from_mei_file(mei_file, json_params, out_dir, buildType):
    annotations =  "--extractAnnotations" if buildType is EditionType.PERFORMER else "--noExpandAnnotations"
    out = f'{out_dir}/music_comments.tex'
    run(['python', str(PIPELINE_SCRIPTS_DIR / 'extract_comments_from_mei.py'), mei_file, json_params, annotations, out])
    return f"\\input{{{out}}}\n"


def write_mei(tree, path):
    """Serialize an lxml tree back to an MEI file (replaces xmlstarlet ed -L)."""
    tree.write(path, pretty_print=True, encoding="utf-8", xml_declaration=True)


def write_pretty_mei(src, dst):
    """Copy a MEI to dst with uniform indentation. The pgHead XSLT emits the
    injected fileDesc unindented (crammed onto single lines); re-indent the whole
    tree so the output/embedded MEI is readable. Only whitespace-only text nodes
    are touched, so significant spaces (e.g. <rend> </rend>) are preserved."""
    tree = ET.parse(src)
    ET.indent(tree, space="   ")
    tree.write(dst, pretty_print=True, encoding="utf-8", xml_declaration=True)


def apply_xslt(tree, xsl_path, **params):
    """Run an XSLT 1.0 stylesheet in-process with libxslt (via lxml) instead of
    shelling out to xsltproc/Saxon. Params are passed as strings."""
    transform = ET.XSLT(ET.parse(xsl_path))
    result = transform(tree, **{k: ET.XSLT.strparam(str(v)) for k, v in params.items()})
    if transform.error_log:
        for entry in transform.error_log:
            log(f"[xslt {xsl_path}] {entry.message}")
    return result


def append_empty_section_after(mei_file, after_label, new_label):
    """Insert an empty <section label="new_label"/> right after the section
    labelled after_label (later filled by coplas-placeholder.xsl)."""
    tree = ET.parse(mei_file)
    matches = tree.getroot().xpath(f'//mei:section[@label="{after_label}"]', namespaces=NSMAP)
    if not matches:
        return
    matches[0].addnext(ET.Element(f'{{{MEI_NS}}}section', label=new_label))
    write_mei(tree, mei_file)


def delete_extra_verses(mei_file):
    """Keep only the first verse of every part (drops <verse n!="1">)."""
    tree = ET.parse(mei_file)
    for verse in tree.getroot().xpath('//mei:verse[@n!="1"]', namespaces=NSMAP):
        verse.getparent().remove(verse)
    write_mei(tree, mei_file)



def insert_title_in_mei(mei_file, section, title):
    title = title.replace('_', ' ').capitalize()

    print(f"Injecting {section} heading {title} into the mei score")

    tree = ET.parse(mei_file)
    measures = tree.getroot().xpath(f'//mei:section[@label="{section}"]/mei:measure[1]',
                                    namespaces=NSMAP)
    if not measures:
        print(f"  no measure found for section '{section}'; skipping title")
        return

    dir_el = ET.SubElement(measures[0], f'{{{MEI_NS}}}dir',
                           place="above", staff="1", tstamp="0")
    rend_el = ET.SubElement(dir_el, f'{{{MEI_NS}}}rend',
                            fontsize="large", fontweight="bold")
    rend_el.text = title
    write_mei(tree, mei_file)

def inject_section_place_holders(mei_file, groups):
    """Reserve vertical space in the MEI for the coplas that will later be
    overlaid on the score (see coplas_overlay.overlay_extra_text). `groups` is
    [(section, [Stanza])] from poem_from_mei.overlay_groups."""
    for section, stanzas in groups:
        overlaid = overlay.overlaid(stanzas)
        if not overlaid:
            print(f'section {section} has no verses to append, skipping')
            continue

        lines, n_stanzas = overlay.placeholder_metrics(overlaid)
        printed_lines = overlay.estimate_placeholder_lines(lines, n_stanzas)
        print("Injecting placeholder for printed lines: %d" % printed_lines)

        injected_section = f"{section}_extra_text"
        append_empty_section_after(mei_file, section, injected_section)

        result = apply_xslt(ET.parse(mei_file), str(XSLT_DIR / 'coplas-placeholder.xsl'),
                            section=injected_section, lines=printed_lines)
        result.write(mei_file, encoding="utf-8", xml_declaration=True)


def _persname(root, xpath, default="[Anónimo]"):
    n = root.xpath(xpath, namespaces=NSMAP)
    return n[0].text if n and n[0].text and n[0].text.strip() else default


def generate_mei(input_mei, order, tmp_dir, output_mei):
    # Fix mei exported from musescore: promote the profile (mei-basic -> mei-all,
    # 5.0+basic -> 5.0) and add an empty <pgHead> under <scoreDef> as the anchor
    # that pgHead.xsl fills in with the title block.
    raw = Path(input_mei).read_text(encoding="utf-8")
    raw = raw.replace("mei-basic", "mei-all").replace("5.0+basic", "5.0")
    tree = ET.parse(BytesIO(raw.encode("utf-8")))
    root = tree.getroot()
    for scoreDef in root.xpath('//mei:score/mei:scoreDef', namespaces=NSMAP):
        ET.SubElement(scoreDef, f'{{{MEI_NS}}}pgHead')

    ordinal = re.sub(r"^0*([0-9]*)", r"\1º", str(order))

    # Title and authors for the pgHead come from the MEI's own titleStmt (single
    # source of truth), not from tonos.json / index.json.
    title = root.xpath('//mei:titleStmt/mei:title[@type="main"]/text()', namespaces=NSMAP)
    title = title[0] if title else ""
    composer = _persname(root, '//mei:composer/mei:persName')
    poet = _persname(root, '//mei:lyricist/mei:persName')

    result = apply_xslt(tree, str(XSLT_DIR / 'pgHead.xsl'), title=title, ordinal=ordinal,
                        poet=poet, composer=composer, footer='no' if CONFIG.book else 'yes')
    result.write(output_mei, encoding="utf-8", xml_declaration=True)


def figured_bass_css(mei_unit):
    """CSS for the figures of the guion (<harm><fb>). Verovio starts them at the
    centre of the notehead, in the roman of the lyrics; here they are centred
    under it, bold and a little smaller, so they do not read as bar numbers or
    lyrics. The accidentals come from the music font, which has no bold and needs
    a size of its own. Sizes follow the unit: 1 MEI unit is 10 SVG units."""
    unit = float(mei_unit) * 10
    # Accidentals and digits are the innermost <tspan>s, told apart by @font-family.
    return ("g.fb text{text-anchor:middle;font-synthesis:none;} "
            "g.fb tspan{font-weight:bold;} "
            f"g.fb tspan.text tspan{{font-size:{unit * 3.9:.0f}px;}} "
            f"g.fb tspan.text tspan[font-family]{{font-size:{unit * 8.6:.0f}px;font-weight:normal;}}")


def verovio_cmd(mei_file, mei_unit, mei_scale, out_svg, footnotes=False):
    """Build the verovio command from the named VEROVIO_OPTIONS/FLAGS."""
    cmd = ["verovio", "--unit", mei_unit, "--scale", mei_scale,
           "--svg-css", figured_bass_css(mei_unit)]
    for key, value in VEROVIO_OPTIONS.items():
        cmd += [f"--{key}", value]
    cmd += VEROVIO_FLAGS
    if not footnotes:
        cmd += VEROVIO_FLAGS_MUSIC_ONLY
    cmd += ["-o", out_svg, mei_file]
    return cmd


# How many times the reserve/pagination loop may go round before settling for
# the safe upper bound. Two passes are enough for every tono of the cancionero;
# the cap only stops a pathological oscillation.
MAX_FOOTNOTE_PASSES = 4


def _render_pass(mei_file, source_mei, mei_unit, mei_scale, tmp_dir, reserved,
                 normalize_ficta=False):
    """One rendering of the scholar edition reserving `reserved` lines of
    footnotes (None = every note of the tono). Returns the lines the busiest
    page of the result actually needs."""
    for svg in glob.glob(os.path.join(tmp_dir, '*.svg')):
        os.remove(svg)
    shutil.copyfile(source_mei, mei_file)

    cmd = ['python', str(PIPELINE_SCRIPTS_DIR / 'expand_annots.py'), mei_file,
           f'{tmp_dir}/expanded.mei', f'{tmp_dir}/annotations.json']
    if reserved is not None:
        cmd += ['--reserved-lines', str(reserved)]
    run(cmd)
    (Path(tmp_dir) / 'expanded.mei').rename(mei_file)

    if normalize_ficta:
        run(['python', str(REPO_ROOT / 'scripts' / 'normalize_ficta.py'), mei_file,
             f'{tmp_dir}/normalized.mei'])
        (Path(tmp_dir) / 'normalized.mei').rename(mei_file)

    workaround_verovio_2divs_bug(mei_file)
    run(verovio_cmd(mei_file, mei_unit, mei_scale, f'{tmp_dir}/output.svg', footnotes=True))

    measured = Path(tmp_dir) / 'footnote-lines.txt'
    run(['python', str(PIPELINE_SCRIPTS_DIR / 'annotate_svg.py'), '--measure',
         tmp_dir, f'{tmp_dir}/annotations.json', str(measured)])
    return int(measured.read_text().strip() or 0)


def render_mei(mei_file, mei_unit, mei_scale, tmp_dir, output_name, expand_annotations, normalize_ficta):
    for svg in glob.glob(os.path.join(tmp_dir, '*.svg')):
        os.remove(svg)

    if expand_annotations:
        # `<pgFoot func="all">` reserves the same room on every page, so the
        # reserve has to cover the busiest page -- and which page is the busiest
        # is only known once the score is paginated, which the reserve itself
        # changes. So: render, measure, render again with what was measured, and
        # stop as soon as what is reserved covers what the rendering needs. The
        # loop only ever ends on a reserve that is enough, never on one that
        # would let the notes overflow the page.
        source_mei = Path(tmp_dir) / 'pre-annots.mei'
        shutil.copyfile(mei_file, source_mei)
        reserved = 0
        for _ in range(MAX_FOOTNOTE_PASSES):
            needed = _render_pass(mei_file, source_mei, mei_unit, mei_scale, tmp_dir,
                                  reserved, normalize_ficta)
            if needed <= reserved:
                break
            reserved = needed
        else:
            # Never settled: fall back to reserving every note, the pre-two-pass
            # behaviour, which is wasteful but cannot come up short.
            log(f'las notas al pie no se estabilizan en {MAX_FOOTNOTE_PASSES} pasadas;'
                f' se reserva el aparato completo')
            _render_pass(mei_file, source_mei, mei_unit, mei_scale, tmp_dir,
                         None, normalize_ficta)
        log(f'notas al pie: {reserved} línea(s) reservadas por página')

        print("Injecting annotations as foot notes into svgs")
        run(['python', str(PIPELINE_SCRIPTS_DIR / 'annotate_svg.py'), tmp_dir, f'{tmp_dir}/annotations.json'])
    else:
        if normalize_ficta:
            run(['python', str(REPO_ROOT / 'scripts' / 'normalize_ficta.py'), mei_file, f'{tmp_dir}/normalized.mei'])
            (Path(tmp_dir) / 'normalized.mei').rename(mei_file)

        workaround_verovio_2divs_bug(mei_file)
        run(verovio_cmd(mei_file, mei_unit, mei_scale, f'{tmp_dir}/output.svg'))

    svgs = sorted(glob.glob(os.path.join(tmp_dir, '*.svg')))
    run(['svgs2pdf', '-m', output_name, '-o', tmp_dir] + svgs)

    if not Path(output_name).is_file():
        f = Path(tmp_dir) / 'output_001.pdf'
        if f.is_file():
            f.rename(f'{tmp_dir}/{output_name}')
        else:
            f = Path(tmp_dir) / 'output.pdf'
            if f.is_file():
                f.rename(f'{tmp_dir}/{output_name}')



def add_titles(mei_file, poem):
    blocks = poem.blocks if poem else []
    # A single overlaid block (e.g. just "Coplas") gets no section heading.
    if len(blocks) == 1 and not blocks[0].custom:
        return
    for block in blocks:
        for section, title in block.titles:
            insert_title_in_mei(mei_file, section, title)





def generate_score(order, data, tmp_dir, buildType):

    mei_unit = str(data.get('meiUnit', DEFAULT_MEI_UNIT))
    mei_scale = str(data.get('meiScale', 100))
    tmp_file = f"{tmp_dir}/tmp1.mei"
    generate_mei(data['meiFile'], order, tmp_dir, tmp_file)
    add_titles(tmp_file, data['poem'])

    write_pretty_mei(tmp_file, f'{tmp_dir}/final.mei')

    if buildType is EditionType.PERFORMER:
        # Render the full version of all sections
        print("Generating performer full score")
        render_mei(tmp_file, mei_unit, mei_scale, tmp_dir, "full-score.pdf", False, True)
        return "full-score.pdf"
    elif buildType is EditionType.SCHOLAR:
        print("Generating scholar score with single verse and expanded annotations")
        single_verse_mei = f'{tmp_dir}/single-verse-sections.mei'
        shutil.copy(tmp_file, single_verse_mei)
        delete_extra_verses(single_verse_mei)
        groups = poem_from_mei.overlay_groups(data['poem']) if data['poem'] else []
        inject_section_place_holders(single_verse_mei, groups)
        single_verse_pdf = f'single_verse_sections.pdf'
        render_mei(single_verse_mei, mei_unit, mei_scale, tmp_dir, single_verse_pdf, True, False)
        overlay.overlay_extra_text(groups, f"{tmp_dir}/{single_verse_pdf}", tmp_dir,
                                   render_latex)
        return single_verse_pdf
    else:
        return None


CRITERIOS_TEX = {
    EditionType.PERFORMER: "criterios-musicales-performer.tex",
    EditionType.SCHOLAR: "criterios-musicales-scholar.tex",
}


def build_values_tex(data, version, buildType):
    """The \\def macros consumed by header.tex via values.tex."""
    tex = format_version(version)
    tex += format_titles(data['number'], data['title'], data['music_author'], data['text_author'])
    tex += format_edition(buildType)
    tex += format_status(data)
    # Address of the tono in the web edition (see web-app/src/tonoPath.js)
    tex += f"\\def\\mytonolink{{\\url{{{WEB_URL}/tono/{data['number']}/{data['slug']}/}}}}\n"
    if CONFIG.pre_release:
        tex += "\\def\\prerelease{true}\n"
    return tex


def music_data_json(data):
    enc = data['encodingProperties']
    return json.dumps({
        "organic": data['organic'],
        "high_clefs": data['high_clefs'],
        "original_armor": enc['originalArmor'],
        "transposition": enc['encodedTransposition'],
        "encoded_armor": enc['encodedArmor'],
    })


def score_includepdf(pdf_path):
    """LaTeX that includes the score PDF. In the KDP layout each page goes in
    scaled and shifted so its ink lands inside KDP_SCORE_MARGINS: the ink box
    is measured, not assumed, since overflowing systems and the coplas overlay
    reach past Verovio's margins. One scale for the whole tono (never above 1,
    so the staff size stays uniform) and one shift per side of the spread, from
    the union of its pages' ink, so every page of the tono is placed alike."""
    options = "pagecommand={\\thispagestyle{score}}"
    if not CONFIG.kdp:
        return f"\\includepdf[pages=-,{options}]{{{pdf_path}}}\n"

    mm = 72 / 25.4
    doc = pymupdf.open(pdf_path)
    W, H = doc[0].rect.width / mm, doc[0].rect.height / mm
    box = pymupdf.Rect()
    for page in doc:
        box |= ink_box(page)
    x0, y0, x1, y1 = (v / mm for v in box)
    m = KDP_SCORE_MARGINS
    scale = min(1.0, (W - m["inner"] - m["outer"]) / (x1 - x0),
                (H - m["top"] - m["bottom"]) / (y1 - y0))
    # pdfpages scales about the page centre, then applies the offset.
    sx0, sx1 = W / 2 + scale * (x0 - W / 2), W / 2 + scale * (x1 - W / 2)
    sy0, sy1 = H / 2 + scale * (y0 - H / 2), H / 2 + scale * (y1 - H / 2)

    def shift(lo, hi):
        """The smallest move that brings the ink inside [lo, hi] of the page."""
        return min(max(0.0, lo), hi)

    dx_recto = shift(m["inner"] - sx0, W - m["outer"] - sx1)  # gutter on the left
    dx_verso = shift(m["outer"] - sx0, W - m["inner"] - sx1)  # gutter on the right
    dy_down = shift(m["top"] - sy0, H - m["bottom"] - sy1)

    def include(n, dx):
        return (f"\\includepdf[pages={n},scale={scale:.4f},{options},"
                f"offset={dx:.2f}mm {-dy_down:.2f}mm]{{{pdf_path}}}")

    lines = []
    for n in range(1, doc.page_count + 1):
        # The page parity is only known to LaTeX. pdfpages negates the x offset
        # on even pages of a twoside document, hence the sign on the verso one.
        lines.append(f"\\clearpage\\ifodd\\value{{page}}{include(n, dx_recto)}"
                     f"\\else{include(n, -dx_verso)}\\fi")
    log(f"KDP: {pdf_path} escala {scale:.3f}, desplazamiento recto {dx_recto:.1f} mm, "
        f"verso {dx_verso:.1f} mm, vertical {dy_down:.1f} mm")
    return "\n".join(lines) + "\n"


def build_tono_body(data, buildType, out_dir, with_criterios=True):
    """The composable body of one tono (intro, text, score, facsímil). Side
    effects: runs pandoc/verovio (via generate_score) and writes intro.tex,
    text_comments.tex, music_comments.tex, facsimil.tex and the score PDF into
    out_dir. Assets are referenced by absolute path, so this body can be \\input
    into either a single-tono document or the book. `with_criterios` prints the
    music-edition criteria (once, up front, in the book). Returns (body tex, score)."""
    os.makedirs(out_dir, exist_ok=True)
    doc = Latex()

    intro = data.get('introductionFile') or ''
    if intro and intro != "null":
        out = f'{out_dir}/intro.tex'
        # The working placeholders of the source (*[TODO: …]*) never reach the PDF; the
        # reconstructed alto is stated even while its paragraph is still a placeholder
        mei = data.get('meiFile') or ''
        voices = reconstructed_voices(Path(mei).read_text(encoding='utf-8')) if mei and Path(mei).is_file() else []
        run(['pandoc', '-o', out, '--from', 'markdown+autolink_bare_uris'],
            input_text=with_alto_notice(strip_placeholders(Path(intro).read_text(encoding='utf-8')), voices))
        doc.section("Introducción").input(out)

    doc.raw(format_text_part(data['poem'], out_dir))

    generated_score = generate_score(data['number'], data, out_dir, buildType)

    doc.section("Edición musical", centered=False)
    if with_criterios:
        doc.input(CRITERIOS_TEX[buildType])

    if generated_score is not None:
        params = music_data_json(data)
        print(params)
        print("Generating comments from mei file")
        doc.raw(generate_music_comments_from_mei_file(data['meiFile'], params, out_dir, buildType))

    doc.raw(generate_audio_link(data, buildType))

    if generated_score is not None:
        doc.raw(score_includepdf(f"{out_dir}/{generated_score}"))

    if CONFIG.with_facsimile:
        (Path(out_dir) / 'facsimil.tex').write_text(get_facsimil(data['facsimileItems']))
        doc.input(f"{out_dir}/facsimil.tex")

    return str(doc), generated_score


def acerca_tex():
    """The closing 'about' page. That of the books speaks of the volume, not of one
    tono, and promises no attached MEI: only the PDFs of single tonos carry it."""
    return "acerca-libro.tex" if CONFIG.book else "acerca.tex"


def build_tono_document(data, buildType, tmp_dir):
    """Full single-tono document: cover + body + acerca."""
    doc = Latex()
    doc.raw(format_init())
    doc.line(f"\\markright{{{escape_latex(data['title'])}}}")
    body, generated_score = build_tono_body(data, buildType, tmp_dir)
    doc.raw(body)
    doc.line("\\clearpage").input(acerca_tex()).raw("\\end{document}")
    return str(doc), generated_score


def book_edition_label(buildType):
    return "Edición para intérpretes" if buildType is EditionType.PERFORMER else "Edición musicológica"


def book_values_tex(edition):
    """Minimal values.tex for the book preamble: the per-tono value macros
    aren't used by the bodies, so just define them to keep nothing undefined."""
    return (f"\\def\\myedition{{{edition}}}\n\\def\\myversion{{}}\n"
            "\\def\\mytitle{}\n\\def\\mystatustext{}\n\\def\\mystatusmusic{}\n")


def git_head():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"]).decode().strip()
    except subprocess.CalledProcessError:
        return "?"


def format_copyright_page(edition):
    """Verso of the title page of every book: license, ISBN (print only) and
    the commit the book was built from, so any copy can be traced."""
    from datetime import date
    isbn = f"ISBN: {CONFIG.isbn}\\\\[1ex]\n" if CONFIG.isbn else ""
    return ("\\clearpage\\thispagestyle{empty}\n"
            "\\null\\vfill\n\\begin{flushleft}\\footnotesize\n"
            "\\textit{Cancionero de Miranda}. "
            f"{edition}.\\\\[1ex]\n"
            "Edición de Fernando Herrera de las Heras.\\\\[1ex]\n"
            f"{isbn}"
            "Publicado bajo licencia Creative Commons Atribución 4.0 (CC BY 4.0).\\\\[1ex]\n"
            "Fuentes, partituras y audio: \\url{https://cdm.humanoydivino.com}\\\\[1ex]\n"
            f"Versión del texto: {git_head()}, {date.today().isoformat()}.\n"
            "\\end{flushleft}\n\\clearpage\n")


def format_book_title_page(edition):
    """First page of a book. On screen it doubles as the cover, with the manuscript
    behind it. In print the cover is a separate file (build_cover.py), so this is a
    plain title page: the same text in black."""
    if CONFIG.kdp:
        size, title, label = "\\LARGE", "Cancionero de Miranda", edition
    else:
        size = "\\Huge"
        title = "\\textcolor{iberianRed}{Cancionero de Miranda}"
        label = f"\\textcolor{{iberianGold}}{{{edition}}}"
    return ("\\begin{titlepage}\n\\centering\n\\vspace*{3cm}\n"
            f"{{\\Huge\\scshape {title}\\par}}\n"
            "\\vspace{1cm}\n"
            f"{{{size} {label}\\par}}\n"
            "\\vspace{1.5cm}\n"
            "{\\fontsize{13}{16}\\selectfont Edición de Fernando Herrera de las Heras\\par}\n"
            "\\vspace{2cm}\n\n"
            "\\parbox[b]{0.6\\textwidth}{\\centering\\itshape\\large "
            "Misçelanea de Tonos de varios autores a 4º do Pe. Dos. de Mirda "
            "da Costa Cappellão cantor da Cappella Real}\n"
            "\\end{titlepage}\n")


def format_book_init(edition):
    """Book preamble + title page + credits + the table of contents."""
    kdp = "\\def\\kdp{true}\n" if CONFIG.kdp else ""
    background = "" if CONFIG.kdp else "\\addcovermanuscriptbackground\n"
    return ("\\documentclass[12pt, a4paper, twoside,hidelinks]{article}\n"
            "\\def\\book{true}\n"
            f"{kdp}"
            "\\usepackage{iberianpolyphony}\n"
            f"{background}"
            "\\input{header.tex}\n"
            "\\begin{document}\n"
            + format_book_title_page(edition)
            + format_copyright_page(edition)
            + "\\tableofcontents\n\\clearpage\n")


def book_part(doc, title):
    """Open a part of a book: a page with only its title, and its entry in the TOC.
    In print it is a right-hand page with a blank back; on screen there are no
    sides, so no blank pages."""
    text = escape_latex(title)
    blank = "\\null\\thispagestyle{empty}\\clearpage"
    doc.line("\\clearpage")
    if CONFIG.kdp:
        doc.line(f"\\ifodd\\value{{page}}\\else{blank}\\fi")
    doc.line("\\thispagestyle{empty}\\phantomsection")
    doc.line(f"\\addcontentsline{{toc}}{{part}}{{{text}}}")
    doc.line("\\null\\vspace{\\stretch{2}}")
    doc.line(f"{{\\centering\\Huge\\scshape\\textcolor{{iberianRed}}{{{text}}}\\par}}")
    doc.line("\\vspace{\\stretch{3}}\\clearpage")
    if CONFIG.kdp:
        doc.line(blank)


def book_heading(doc, title, number=None):
    """Open a unit of a book (chapter of the study, tono, appendix) on a new page:
    TOC entry, running head and heading."""
    text = escape_latex(title)
    # Spanish babel prints the dot after the number in the TOC, not in the bookmarks.
    toc = f"\\numberline{{\\texorpdfstring{{{number}}}{{{number}.}}}}{text}" if number is not None else text
    label = f"{number}. {text}" if number is not None else text
    doc.line("\\clearpage").line("\\phantomsection")
    doc.line(f"\\addcontentsline{{toc}}{{section}}{{{toc}}}")
    doc.line(f"\\markright{{{text}}}")
    doc.line(f"\\section*{{\\centering\\Huge {label}}}")


# The study and the appendices printed by the books. Their outlines (titles, in
# order, with their sections) are public; each text, once written, is read from
# estudio/, which is not in the public repository and may be missing.
STUDY_OUTLINE = BASE_DIR / "estudio-placeholder.md"
STUDY_TEXTS_DIR = REPO_ROOT / "estudio" / "capitulos"
APPENDICES_OUTLINE = BASE_DIR / "apendices-placeholder.md"
APPENDICES_TEXTS_DIR = REPO_ROOT / "estudio" / "apendices"


def split_chapter(md):
    """(title, body) of a chapter: its level-1 heading and what follows it."""
    first, _, body = md.lstrip().partition("\n")
    if not first.startswith("# "):
        raise ValueError(f"El texto no empieza por «# Título»: {first!r}")
    return first[2:].strip(), body


def load_chapters(outline_file, texts_dir):
    """The chapters of an outline as [(title, markdown)], in its order. Chapter N
    comes from texts_dir/NN-*.md if that file exists and from the outline
    otherwise."""
    outline = re.sub(r"<!--.*?-->", "", outline_file.read_text(encoding='utf-8'), flags=re.S)
    chapters, pending = [], []
    for n, chunk in enumerate(re.split(r"^(?=# )", outline.strip(), flags=re.M)[1:], 1):
        written = sorted(texts_dir.glob(f"{n:02d}-*.md"))
        if len(written) > 1:
            raise ValueError(f"Hay más de un fichero para el número {n} de {texts_dir.name}: "
                             + ", ".join(p.name for p in written))
        if written:
            chapters.append(split_chapter(strip_placeholders(written[0].read_text(encoding='utf-8'))))
        else:
            chapters.append(split_chapter(chunk))
            pending.append(chapters[-1][0])
    if pending:
        print(f"AVISO: {texts_dir.name} en preparación ({len(pending)} de {len(chapters)}): "
              + "; ".join(pending))
    return chapters


def add_chapter(doc, title, md, out, number=None):
    run(['pandoc', '-o', out, '--from', 'markdown+autolink_bare_uris'], input_text=md)
    book_heading(doc, title, number)
    doc.input(out)


def add_study(doc, tmp_dir):
    """The part «Estudio». Returns the number of its last chapter."""
    book_part(doc, "Estudio")
    chapters = load_chapters(STUDY_OUTLINE, STUDY_TEXTS_DIR)
    for n, (title, md) in enumerate(chapters, 1):
        add_chapter(doc, title, md, f"{tmp_dir}/capitulo-{n:02d}.tex", n)
    return len(chapters)


def add_appendices(doc, tmp_dir):
    book_part(doc, "Apéndices")
    for n, (title, md) in enumerate(load_chapters(APPENDICES_OUTLINE, APPENDICES_TEXTS_DIR), 1):
        add_chapter(doc, title, md, f"{tmp_dir}/apendice-{n:02d}.tex")


def build_book_tono(data, buildType, out_dir):
    """Body of one tono of a book, with its own debug.log and its output in
    build.log so parallel workers don't interleave. Returns (body, error): the
    error travels as text because our exceptions can't be pickled."""
    os.makedirs(out_dir, exist_ok=True)
    parent_tmp, CONFIG.tmp_dir = CONFIG.tmp_dir, out_dir
    try:
        with open(os.path.join(out_dir, "build.log"), "w") as lf, \
             contextlib.redirect_stdout(lf), contextlib.redirect_stderr(lf):
            body, _ = build_tono_body(data, buildType, out_dir, with_criterios=False)
        return body, None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    finally:
        CONFIG.tmp_dir = parent_tmp


def build_book_tonos(tonos, buildType, tmp_dir):
    """The bodies of every tono of a book, in order, built in parallel: they
    don't depend on each other, only the final LaTeX run needs them all."""
    workers = resolve_worker_count(CONFIG.jobs, len(tonos))
    print(f"Construyendo {len(tonos)} tonos con {workers} worker(s)...", flush=True)
    bodies = {}
    ctx = multiprocessing.get_context("fork")  # inherit the configured CONFIG
    with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
        futures = {ex.submit(build_book_tono, data, buildType, f"{tmp_dir}/t{data['number']}"): data
                   for data in tonos}
        for fut in as_completed(futures):
            n = futures[fut]['number']
            bodies[n], error = fut.result()
            if error:
                ex.shutdown(wait=False, cancel_futures=True)
                sys.exit(f"FALLO en el tono {n} [{buildType}]: {error}\n"
                         f"Ficheros intermedios en {tmp_dir}/t{n}")
            print(f"  ✓ tono {n} ({len(bodies)}/{len(tonos)})", flush=True)
    return [bodies[data['number']] for data in tonos]


def build_book(tonos, buildType, tmp_dir):
    """One LaTeX document with every tono: global cover + TOC, then three
    parts: the study, closed by the edition criteria; the edition, with each
    tono's body (no per-tono cover); and the appendices. Continuous page numbering
    and `acerca` once at the end. `tonos` is a list of prepared data dicts."""
    edition = book_edition_label(buildType)
    (Path(tmp_dir) / 'values.tex').write_text(book_values_tex(edition))

    doc = Latex()
    doc.raw(format_book_init(edition))
    last = add_study(doc, tmp_dir)
    book_heading(doc, "Criterios de edición", last + 1)
    doc.input(CRITERIOS_TEX[buildType])
    book_part(doc, "Edición")

    for data, body in zip(tonos, build_book_tonos(tonos, buildType, tmp_dir)):
        book_heading(doc, data['title'], data['number'])
        doc.raw(body)

    add_appendices(doc, tmp_dir)
    doc.line("\\clearpage").input(acerca_tex()).raw("\\end{document}")
    return str(doc)


FACSIMILE_BOOK = "facsimile"
FACSIMILE_BOOK_LABEL = "Facsímiles"


def build_facsimile_book(tonos, tmp_dir):
    """The facsimile annex to the editions built with --without-facsimile: a
    global cover + TOC + study, then only each tono's facsimile pages, under the
    same headings as the book so the two can be read side by side."""
    (Path(tmp_dir) / 'values.tex').write_text(book_values_tex(FACSIMILE_BOOK_LABEL))

    doc = Latex()
    doc.raw(format_book_init(FACSIMILE_BOOK_LABEL))
    add_study(doc, tmp_dir)
    book_part(doc, "Facsímiles")

    for data in tonos:
        n, title = data['number'], data['title']
        if not data.get('facsimileItems'):
            print(f"** Facsímiles: tono {n} sin facsímiles, se omite **")
            continue
        print(f"** Facsímiles: tono {n}: {title} **")
        # No floats here, unlike add_image: a float page drifts away from the
        # heading, the TOC anchor and the running head that belong to it.
        for i, item in enumerate(data['facsimileItems']):
            if i == 0:
                book_heading(doc, title, n)
            else:
                doc.line("\\clearpage")
            height = "0.8" if i == 0 else "0.9"
            doc.line("\\begin{center}")
            doc.line(f"\\captionof{{figure}}{{{item['name']}}}")
            doc.line(f"\\includegraphics[width=0.95\\linewidth,height={height}\\textheight,"
                     f"keepaspectratio]{{{resized_image('facsimil-images', item['file'])}}}")
            doc.line("\\end{center}")

    add_appendices(doc, tmp_dir)
    doc.line("\\clearpage").input(acerca_tex()).raw("\\end{document}")
    return str(doc)


# Cap on the LaTeX passes of a book (see render_book); two or three are enough.
MAX_BOOK_PASSES = 5


def render_book(tmp_dir, file):
    """Run LaTeX until the TOC settles. The first pass has no TOC and the second
    prints one with the page numbers of the first, which are wrong if the TOC
    itself has pushed the rest of the book: only a pass that writes the same TOC
    it has printed is good."""
    toc = (Path(tmp_dir) / file).with_suffix('.toc')
    printed = None
    for n in range(1, MAX_BOOK_PASSES + 1):
        print(f"Rendering book — pass {n}")
        render_latex(tmp_dir, file)
        written = toc.read_bytes()
        if written == printed:
            return
        printed = written
    print(f"AVISO: el índice no se estabiliza en {MAX_BOOK_PASSES} pasadas; revisa sus números de página")


def generate_book(scores, status, tono_limit, book, tmp_dir):
    """Prepare the tonos and render the whole-book PDF. `book` is an EditionType
    or FACSIMILE_BOOK. `tono_limit` (1-based) builds only the first N tonos, for
    testing."""
    tonos = []
    for i, score in enumerate(scores):
        if tono_limit and i >= tono_limit:
            break
        if not score.get('meiFile') or score['meiFile'] in ("", "null"):
            continue
        tonos.append(prepare_tono_data(score, status[i] if i < len(status) else {}))

    if book == FACSIMILE_BOOK:
        latex_str = build_facsimile_book(tonos, tmp_dir)
        name = "Facsimiles"
    else:
        latex_str = build_book(tonos, book, tmp_dir)
        name = f"{book.value.capitalize()}_libro{facsimile_suffix()}"
    (Path(tmp_dir) / 'tmp.tex').write_text(latex_str)
    render_book(tmp_dir, 'tmp.tex')

    os.makedirs("output", exist_ok=True)
    out = f"output/Cancionero_de_Miranda_{name}{'_kdp' if CONFIG.kdp else ''}.pdf"
    shutil.move(f"{tmp_dir}/tmp.pdf", out)
    print(f"Libro generado: {out}")
    if CONFIG.kdp:
        # Reported, not fatal: a test build of a few tonos is always short of
        # KDP's 24-page minimum, and the PDF is still worth looking at.
        print("Comprobando requisitos de KDP")
        try:
            run(['python', str(PIPELINE_SCRIPTS_DIR / 'kdp_preflight.py'), out])
        except CommandError as exc:
            print(f"AVISO: el PDF no cumple los requisitos de KDP:\n{exc.output}")
    return out


# A key signature as a signed count (sharps +, flats -). Transposing the score
# up a perfect fourth (the inverse of the '-P4' encoding) shifts it one flat.
_ARMOR_UNTRANSPOSE = {'': 0, '-P4': -1}


def _armor_signed(a):
    return 0 if not a or a == 'n' else int(a[:-1]) * (1 if a.endswith('s') else -1)


def _armor_str(v):
    return 'n' if v == 0 else f"{abs(v)}{'s' if v > 0 else 'f'}"


def derive_armor(mei_file, transposition):
    """(originalArmor, encodedArmor) from the MEI. encodedArmor is the first
    scoreDef's key signature; originalArmor is it un-transposed by the editorial
    transposition.

    The signature is read from the scoreDef's own @keysig -- where the corpus
    declares it, one signature for the whole score (see GUIDELINES.md) -- and
    from its staffDefs only when a staff carries one of its own. Looking at the
    staffDefs alone made every score with a signature read as 'n', so the
    "Armadura" line of the 42 tonos that have one was wrong."""
    root = ET.parse(mei_file).getroot()
    score_defs = root.xpath('(//mei:scoreDef)[1]', namespaces=NSMAP)
    sigs = {sd.get('keysig')
            for sd in root.xpath('(//mei:scoreDef)[1]//mei:staffDef', namespaces=NSMAP)
            if sd.get('keysig')}
    if len(sigs) == 1:
        encoded = next(iter(sigs))
    elif score_defs and score_defs[0].get('keysig'):
        encoded = score_defs[0].get('keysig')
    else:
        encoded = 'n'
    if transposition not in _ARMOR_UNTRANSPOSE:
        print(f"  WARNING: unknown transposition {transposition!r}; originalArmor=encodedArmor")
    original = _armor_str(_armor_signed(encoded) + _ARMOR_UNTRANSPOSE.get(transposition, 0))
    return original, encoded


def derive_high_clefs(mei_file):
    """True when the source is written in claves altas: the top staff's original
    clef is G2. The original clef comes from the first <rdg type="app_clefs">,
    which lists only the staves whose clef differs from the modern one; a staff
    absent from it keeps its clef, so the first scoreDef gives it.

    Deriving it from the transposition was wrong: tono 34 is transposed a fourth
    down by an indication in the guion although it is written in claves bajas."""
    root = ET.parse(mei_file).getroot()
    top = min(root.xpath('(//mei:scoreDef)[1]//mei:staffDef/@n', namespaces=NSMAP), key=int)
    clef = root.xpath(f'(//mei:rdg[@type="app_clefs"])[1]//mei:staffDef[@n="{top}"]/mei:clef',
                      namespaces=NSMAP)
    if clef:
        shape, line = clef[0].get('shape'), clef[0].get('line')
    else:
        staff_def = root.xpath(f'(//mei:scoreDef)[1]//mei:staffDef[@n="{top}"]', namespaces=NSMAP)[0]
        inner = staff_def.xpath('mei:clef', namespaces=NSMAP)
        shape = inner[0].get('shape') if inner else staff_def.get('clef.shape')
        line = inner[0].get('line') if inner else staff_def.get('clef.line')
    return (shape, line) == ('G', '2')


def prepare_tono_data(data, status):
    """Resolve file paths and enrich a tono's config for building: full paths,
    the parsed poem, authors/status/organic, armor, high-clefs flag. Returns the
    data dict (a copy)."""
    directory = 'tonos/' + data['path']
    data = {key: directory + "/" + data[key]  if key in [ 'introductionFile', 'meiFile'] and data[key] != "" else data[key] for key in data.keys()}

    # The poetic text and notes live in the MEI (<back><div type="poem">), the
    # single source Verovio already loads; parse it into a rich Poem object.
    data['poem'] = poem_from_mei.parse(data['meiFile'])

    # The rendered title comes from the MEI's titleStmt (cover, pgHead, book all
    # agree); tonos.json keeps its own title only for work selection.
    mt = ET.parse(data['meiFile']).getroot().xpath(
        '//mei:titleStmt/mei:title[@type="main"]/text()', namespaces=NSMAP)
    if mt and mt[0].strip():
        data['title'] = mt[0].strip()

    composer, lyricist = get_entries_from_mei(data['meiFile'])
    data['music_author'] = composer
    data['text_author'] = lyricist
    data['phases'] = status.get('phases', {})
    data['complete'] = status.get('complete', False)
    data['organic'] = status.get('organic', '')

    # Key signatures come from the MEI (single source of truth): encodedArmor is
    # the score's keySig; originalArmor is it un-transposed by the editorial
    # transposition (which stays in tonos.json as encodedTransposition).
    encoding = data['encodingProperties']
    original, encoded = derive_armor(data['meiFile'], encoding.get('encodedTransposition', ''))
    encoding['originalArmor'], encoding['encodedArmor'] = original, encoded
    data['high_clefs'] = derive_high_clefs(data['meiFile'])
    return data


def generate_tono(data, status, tmp_dir, buildType):

    if 'meiFile' not in data or data['meiFile'] == "" or  data['meiFile'] == "null":
        return

    print(f"** Building tono {data['number']}: {data['title']} type: {buildType} **")

    data = prepare_tono_data(data, status)

    # Version from the sources the PDF depends on. The text now lives in the MEI,
    # so meiFile's git history already captures text/notes changes.
    files = [data[key] for key in ['meiFile', 'introductionFile'] if data.get(key)]
    vers = get_version_from_git(files)
    print(f"Version based on # of git revisions: {vers}")

    values = build_values_tex(data, vers, buildType)
    latexStr, generated_score = build_tono_document(data, buildType, tmp_dir)

    (Path(tmp_dir) / 'values.tex').write_text(values)
    (Path(tmp_dir) / 'tmp.tex').write_text(latexStr)

    print("Rendering final pdf")
    render_latex(tmp_dir, 'tmp.tex')

    os.makedirs("output", exist_ok=True)

    pdfname = output_pdf_path(data, buildType)
    meiname = f'output/{str(data["number"]).zfill(2)}_{normalize_title(data["title"])}.mei'

    if generated_score is not None and (Path(tmp_dir) / 'final.mei').exists():
        shutil.copy(f'{tmp_dir}/final.mei', meiname)
        print(f"MEI score: {meiname}")

        # MuseScore and other importers choke on the critical apparatus.
        basicname = meiname.replace('.mei', '-basic.mei')
        attachments = [meiname]
        try:
            run(['python', str(REPO_ROOT / 'scripts' / 'simplify_to_mei_basic.py'),
                 meiname, '-o', basicname, '-q'])
            attachments.append(basicname)
            print(f"MEI basic: {basicname}")
        except CommandError as exc:
            print(f"AVISO: no se pudo generar el MEI Basic: {exc}")

        # Embed the MEI as a document-level attachment (replaces pdftk attach_files).
        doc = pymupdf.open(f'{tmp_dir}/tmp.pdf')
        for attachment in attachments:
            doc.embfile_add(os.path.basename(attachment), Path(attachment).read_bytes(),
                            filename=os.path.basename(attachment))
        doc.save(pdfname, garbage=3, deflate=True)
        doc.close()
    else:
        shutil.move(f'{tmp_dir}/tmp.pdf', pdfname)

    print("Tono generado: ")
    print(f"\t{pdfname}")
    print(f"\t{meiname}")

    return pdfname


def run_doctor(verbose=True):
    """Check that every external tool and Python module the pipeline needs is
    available. Returns True if all present. With verbose=False only missing
    dependencies are printed (used as a preflight before building)."""
    import importlib.util

    checks = []  # (category, name, ok, detail)
    for tool in REQUIRED_TOOLS:
        path = shutil.which(tool)
        checks.append(("herramienta", tool, path is not None, path or "NO ENCONTRADO en PATH"))
    for mod in REQUIRED_PYTHON:
        found = importlib.util.find_spec(mod) is not None
        checks.append(("módulo Python", mod, found, "instalado" if found else "NO INSTALADO (pip install -r requirements.txt)"))

    missing = [c for c in checks if not c[2]]

    if verbose:
        print("Comprobando dependencias del pipeline:\n")
        for category, name, ok, detail in checks:
            print(f"  {'✓' if ok else '✗'} [{category}] {name} — {detail}")
        print()

    if missing:
        if not verbose:
            print("Faltan dependencias necesarias:")
            for category, name, ok, detail in missing:
                print(f"  ✗ [{category}] {name} — {detail}")
        print(f"\n{len(missing)} dependencia(s) ausente(s). "
              f"Instálalas o usa --skip-doctor para intentarlo igualmente.")
        return False

    if verbose:
        print("Todo listo: todas las dependencias están disponibles.")
    return True


def normalize_title(title):
    return unicodedata.normalize('NFKD', title).encode('ascii', 'ignore').decode('ascii').replace(' ', '_')


def facsimile_suffix():
    """Marks in the file name an edition built without the facsimile pages."""
    return "" if CONFIG.with_facsimile else "_without_facsimile"


def output_pdf_path(data, buildType):
    return (f'output/{str(data["number"]).zfill(2)}_{normalize_title(data["title"])}'
            f'_{buildType.value.capitalize()}_edition{facsimile_suffix()}.pdf')


def tono_input_files(data):
    """Source files (unresolved config) whose contents affect this tono's PDF.
    The poetic text + notes live in the MEI now, so meiFile covers them."""
    directory = 'tonos/' + data['path']
    files = []
    for key in ('meiFile', 'introductionFile'):
        v = data.get(key, '')
        if v and v != "null":
            files.append(f"{directory}/{v}")
    return files


def _hash_paths(hasher, paths):
    for p in sorted(paths):
        hasher.update(b'\0' + p.encode() + b'\0')
        try:
            with open(p, 'rb') as f:
                hasher.update(f.read())
        except FileNotFoundError:
            hasher.update(b'MISSING')


def shared_assets_hash():
    h = hashlib.sha256()
    _hash_paths(h, SHARED_ASSETS)
    return h.hexdigest()


def tool_versions_hash():
    """Best-effort fingerprint of the external tools that shape the output."""
    h = hashlib.sha256()
    for cmd in (['verovio', '--version'], [CONFIG.latex_engine, '--version'], ['pandoc', '--version']):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout or ""
        except Exception:
            out = ""
        h.update(cmd[0].encode())
        h.update(out.encode())
    return h.hexdigest()


def compute_job_fingerprint(data, tono_status, index_entry, buildType, shared_hash, tool_hash):
    """index_entry is this tono's entry in tonos/index.json. Only the organic is
    read from it at build time, but the whole entry is fingerprinted: it is
    derived from the MEI and status.json (scripts/build_index.py), so a change
    there means the tono's data moved and its PDFs are stale."""
    h = hashlib.sha256()
    h.update(shared_hash.encode())
    h.update(tool_hash.encode())
    h.update(str(buildType).encode())
    h.update(json.dumps(data, sort_keys=True, ensure_ascii=True).encode())
    h.update(json.dumps(tono_status, sort_keys=True, ensure_ascii=True).encode())
    h.update(json.dumps(index_entry, sort_keys=True, ensure_ascii=True).encode())
    _hash_paths(h, tono_input_files(data))
    return h.hexdigest()


def load_manifest():
    try:
        with open(BUILD_MANIFEST) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_manifest(manifest):
    os.makedirs("output", exist_ok=True)
    with open(BUILD_MANIFEST, "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)


def resolve_worker_count(requested, njobs):
    """How many tonos to build in parallel. requested>0 caps it; 0 = auto
    (leave 2 cores free); never more than the number of jobs."""
    if njobs <= 1:
        return 1
    if requested and requested > 0:
        return min(requested, njobs)
    return max(1, min((os.cpu_count() or 2) - 2, njobs))


def build_one(job, parent_tmp):
    """Build a single (tono, status, buildType) job in its own temp dir, with
    stdout/stderr captured to a per-job log so parallel workers don't interleave.
    Returns (label, status, error, pdf_path, fingerprint). Module-level + a fork
    context (see main) so workers inherit the configured CONFIG."""
    tono, tono_status, buildType, fingerprint, pdf_path = job
    label = f"tono {tono['number']} [{buildType}]"
    job_tmp = tempfile.mkdtemp(prefix=f"{tono['path']}-{buildType.value}-", dir=parent_tmp)
    CONFIG.tmp_dir = job_tmp
    try:
        with open(os.path.join(job_tmp, "build.log"), "w") as lf, \
             contextlib.redirect_stdout(lf), contextlib.redirect_stderr(lf):
            generate_tono(tono, tono_status, job_tmp, buildType)
        return (label, "ok", None, pdf_path, fingerprint)
    except Exception as e:
        return (label, "failed", f"{type(e).__name__}: {e}", pdf_path, fingerprint)
    finally:
        if not CONFIG.debug:
            shutil.rmtree(job_tmp, ignore_errors=True)


def build_jobs(scores, status, tono_idx, edition):
    """Return the list of (tono, status, buildType) to generate."""
    editions = [EditionType(edition)] if edition else list(EditionType)
    indices = [tono_idx] if tono_idx is not None else range(len(scores))
    jobs = []
    for idx in indices:
        tono_status = status[idx] if idx < len(status) else {}
        for buildType in editions:
            jobs.append((scores[idx], tono_status, buildType))
    return jobs


def print_summary(results):
    ok = [r for r in results if r[1] == "ok"]
    skipped = [r for r in results if r[1] == "skipped"]
    failed = [r for r in results if r[1] == "failed"]
    marks = {"ok": "✓", "skipped": "•", "failed": "✗"}
    print("\n" + "=" * 64)
    print(f"Resumen: {len(ok)} ok, {len(skipped)} sin cambios, "
          f"{len(failed)} con fallo, {len(results)} total")
    for label, st, err in results:
        print(f"  {marks[st]} {label}" + (" (sin cambios)" if st == "skipped" else ""))
    if failed:
        print("\nDetalle de los fallos:")
        for label, st, err in failed:
            print(f"\n--- {label} ---\n{err}")
    print("=" * 64)


def main():
    parser = argparse.ArgumentParser(
        description="Genera los PDFs (edición de intérpretes y musicológica) del Cancionero de Miranda")
    parser.add_argument("tono", nargs="?", type=int,
                        help="Número de tono (1-based). Si se omite, se generan todos.")
    parser.add_argument("edition", nargs="?", choices=[e.value for e in EditionType],
                        help="Tipo de edición. Si se omite, se generan ambas.")
    parser.add_argument("--fail-fast", action="store_true",
                        help="Detenerse en el primer fallo en vez de continuar con el resto.")
    parser.add_argument("--force", action="store_true",
                        help="Regenerar aunque el manifiesto indique que no hay cambios.")
    parser.add_argument("--doctor", action="store_true",
                        help="Comprobar que están todas las dependencias y salir.")
    parser.add_argument("--skip-doctor", action="store_true",
                        help="No comprobar las dependencias antes de generar.")
    parser.add_argument("--keep-tmp", action="store_true",
                        help="Manetener los ficheros intermedios al terminar (por defecto se borran).")
    parser.add_argument("-j", "--jobs", type=int, default=0,
                        help="Nº de tonos a construir en paralelo (0 = auto según CPU, 1 = secuencial).")
    parser.add_argument("--book", nargs="?", const="performer",
                        choices=[e.value for e in EditionType] + [FACSIMILE_BOOK],
                        help="Generar un único PDF 'libro' con todos los tonos seguidos "
                             "(sin portadas por tono, páginas continuas e índice). "
                             "Edición opcional: --book scholar (por defecto performer). "
                             "--book facsimile genera solo los facsímiles de cada tono, "
                             "como anexo de las ediciones --without-facsimile. "
                             "Con un número de tono, hace un libro de los primeros N (prueba).")
    parser.add_argument("--without-facsimile", action="store_true",
                        help="Generar la edición sin las páginas de facsímil "
                             "(se añade '_without_facsimile' al nombre del PDF).")
    parser.add_argument("--kdp", action="store_true",
                        help="Con --book: maquetar para imprimir en Amazon KDP (márgenes "
                             "interiores, enlaces sin color, facsímiles a resolución completa) "
                             "y comprobar sus requisitos. Se añade '_kdp' al nombre del PDF.")
    parser.add_argument("--isbn", default="",
                        help="ISBN que imprimir en la página de créditos (con --kdp).")
    parser.add_argument("--engine", default=LATEX_RENDERED,
                        choices=["pdflatex", "lualatex", "xelatex"],
                        help="Motor LaTeX a usar (por defecto pdflatex).")
    args = parser.parse_args()

    if args.book == FACSIMILE_BOOK and args.without_facsimile:
        parser.error("--book facsimile y --without-facsimile son incompatibles")
    if args.kdp and not args.book:
        parser.error("--kdp solo tiene sentido con --book")

    if args.doctor:
        sys.exit(0 if run_doctor(verbose=True) else 1)

    if not args.skip_doctor and not run_doctor(verbose=False):
        sys.exit(3)

    tmp_dir = tempfile.mkdtemp()
    CONFIG.tmp_dir = tmp_dir
    CONFIG.debug = args.keep_tmp
    CONFIG.latex_engine = args.engine
    CONFIG.with_facsimile = not args.without_facsimile
    CONFIG.kdp = args.kdp
    CONFIG.book = bool(args.book)
    CONFIG.isbn = args.isbn
    CONFIG.jobs = args.jobs
    if args.kdp:
        CONFIG.facsimile_resize = "100"  # scans are 300 dpi; KDP wants that on paper

    with open(os.path.join("tonos", "tonos.json")) as f:
        config = json.load(f)
        scores = config['scores']
        for index, score in enumerate(scores):
            score['number'] = str(index + 1)
        # Single source of truth for the base URL (was duplicated as a constant).
        base = config.get('settings', {}).get('basePath')
        if base:
            CONFIG.base_url = base.rstrip('/')

    with open(os.path.join("tonos", "status.json")) as f:
        status = json.load(f)

    # Organic and the full phase map (with the phases that do not apply) are
    # derived from each MEI and cached in tonos/index.json (see
    # scripts/build_index.py). Merge them into the status entries so the rest
    # of the pipeline reads them from there. The entries are
    # also kept around per tono, to fingerprint each one with its own (below).
    index_by_path = {}
    try:
        with open(os.path.join("tonos", "index.json")) as f:
            index_by_path = {e['path']: e for e in json.load(f)}
        for i, score in enumerate(scores):
            if i < len(status):
                entry = index_by_path.get(score['path'], {})
                for key in ('organic', 'phases', 'complete'):
                    if key in entry:
                        status[i][key] = entry[key]
    except FileNotFoundError:
        pass

    if args.book:
        book = FACSIMILE_BOOK if args.book == FACSIMILE_BOOK else EditionType(args.book)
        generate_book(scores, status, args.tono, book, tmp_dir)
        if not CONFIG.debug:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    tono_idx = None
    if args.tono is not None:
        tono_idx = args.tono - 1
        if tono_idx < 0 or tono_idx >= len(scores):
            print(f"No such tono: {args.tono}", file=sys.stderr)
            sys.exit(2)

    jobs = build_jobs(scores, status, tono_idx, args.edition)

    # Fingerprints for incremental builds (computed once per run).
    shared_hash = shared_assets_hash()
    tool_hash = tool_versions_hash()
    manifest = load_manifest()

    # Decide skip vs build up-front (cheap), then build — possibly in parallel.
    results = []
    to_build = []
    for tono, tono_status, buildType in jobs:
        label = f"tono {tono['number']} [{buildType}]"
        fingerprint = compute_job_fingerprint(tono, tono_status, index_by_path.get(tono['path'], {}),
                                              buildType, shared_hash, tool_hash)
        pdf_path = output_pdf_path(tono, buildType)
        if not args.force and manifest.get(pdf_path) == fingerprint and os.path.exists(pdf_path):
            print(f"=== Skipping {label} (sin cambios) ===")
            results.append((label, "skipped", None))
        else:
            to_build.append((tono, tono_status, buildType, fingerprint, pdf_path))

    workers = resolve_worker_count(args.jobs, len(to_build))

    def record(res):
        """Consume a finished job in the main process (manifest writes are serial
        here, so no locking needed). Returns the job status."""
        label, st, err, pdf_path, fingerprint = res
        if st == "ok":
            manifest[pdf_path] = fingerprint
            print(f"  ✓ {label}", flush=True)
        else:
            manifest.pop(pdf_path, None)
            print(f"  ✗ FALLO en {label}: {err}", file=sys.stderr, flush=True)
        save_manifest(manifest)
        results.append((label, st, err))
        return st

    try:
        if to_build:
            print(f"\nConstruyendo {len(to_build)} job(s) con {workers} worker(s)...")
        if workers <= 1:
            for job in to_build:
                if record(build_one(job, tmp_dir)) == "failed" and args.fail_fast:
                    break
        else:
            ctx = multiprocessing.get_context("fork")  # inherit the configured CONFIG
            with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
                futures = [ex.submit(build_one, job, tmp_dir) for job in to_build]
                for fut in as_completed(futures):
                    if record(fut.result()) == "failed" and args.fail_fast:
                        for f in futures:
                            f.cancel()
                        break
    finally:
        if not CONFIG.debug:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            print(f"\nIntermediate files kept under {tmp_dir}")

    print_summary(results)
    if any(st == "failed" for _, st, _ in results):
        sys.exit(1)



if __name__ == "__main__":
    main()

