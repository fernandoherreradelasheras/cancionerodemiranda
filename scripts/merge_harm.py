import lxml.etree as ET
import sys
import argparse
import re
from fractions import Fraction

xml_ns = 'http://www.w3.org/XML/1998/namespace'
mei_ns = 'http://www.music-encoding.org/ns/mei'

disonancias_map = {
    'P': 'nota de paso ascendente',
    'N': 'bordadura superior',
    'D': 'doble bordadura superior luego inferior',
    'E': 'échappée superior',
    'C': 'nota cambiata corta ascendente',
    'K': 'nota cambiata larga ascendente',
    'A': 'anticipación ascendente',
    'I': 'nota cambiata ascendente inversa',
    'J': 'échappée superior inversa',
    'S': 'suspensión ternaria',
    'G': 'agente de suspensión ternaria',
    'F': 'suspensión falsa abordada por grado ascendente',
    'x': 'resolución contra disonancia de suspensión',
    'M': 'suspensión con agente faltante abordada por grado ascendente',
    'o': 'suspensión puramente ornamental',
    'Q': 'nota de paso ascendente disonante en tercer cuarto',
    'B': 'bordadura superior disonante en tercer cuarto',
    'T': 'apoyatura abordada desde abajo',
    'V': 'nota de paso ascendente acentuada',
    'W': 'bordadura superior acentuada',
    'Y': 'solo disonante contra disonancia conocida asc.',
    'Z': 'disonancia no clasificada, intervalo de 2ª o 7ª',
    'p': 'nota de paso descendente',
    'n': 'bordadura inferior',
    'd': 'doble bordadura inferior luego superior',
    'e': 'échappée inferior',
    'c': 'nota cambiata corta descendente',
    'k': 'nota cambiata larga descendente',
    'a': 'anticipación descendente',
    'i': 'nota cambiata descendente inversa',
    'j': 'échappée inferior inversa',
    's': 'suspensión binaria',
    'g': 'agente de suspensión binaria',
    'f': 'suspensión falsa abordada por grado descendente',
    'r': 'suspensión con nota repetida',
    'm': 'suspensión con agente faltante abordada por grado descendente',
    'h': 'idioma chanson',
    'q': 'nota de paso descendente disonante en tercer cuarto',
    'b': 'bordadura inferior disonante en tercer cuarto',
    't': 'apoyatura abordada desde arriba',
    'v': 'nota de paso descendente acentuada',
    'w': 'bordadura inferior acentuada',
    'y': 'solo disonante contra disonancia conocida desc.',
    'z': 'disonancia no clasificada, intervalo de 4ª'
}


# --- Suspension agents labelled as weak dissonances --------------------------
#
# humlib's "dissonant" filter (the one verovio applies) classifies each
# dissonant note through an if / else if chain in which the weak-dissonance
# branch (passing tones, neighbours, échappées...) comes before the suspension
# branch. A note enters the weak branch as long as it is not longer than the
# previous note of its own voice, and there its label depends only on the
# melodic contour of that voice: whether the note it clashes with is a
# suspension is never checked. Once labelled, the suspension branch is not tried
# for that note. As a result, a voice acting as the agent of a suspension gets
# "g" when its previous note is shorter than the dissonant one, but a
# weak-dissonance label when it is just as long.
#
# Example: tono 14, m. 10, beat 1. Tiple 2 re-attacks D5, a seventh against E3
# in the guion and E4 in the tenor; both reach E by step from D and then leap
# down to A. humlib labels the D5 as a suspension ("s") and the tenor, which
# comes from a quarter note, as its agent ("g"); but the guion, which comes from
# a half note, gets "E" (upper échappée). Replacing that half note by two quarter
# notes in the kern makes the guion get "g".
#
# Fix (correct_suspension_agents): a note with a weak-dissonance label, attacked
# at the same tstamp at which another voice has a suspension, dissonant against
# the suspended note and consonant with every other voice, is the agent of that
# suspension and gets the matching agent label (s/o -> g, S -> G). If it is also
# dissonant against some voice that is not suspended, humlib's label is kept,
# since the weak dissonance may be real. Dissonance follows humlib: seconds and
# sevenths (compound too) and fourths whose lower note is the lowest sounding one.
#
# As a safeguard, humlib's suspension label alone is not taken as proof: a
# suspension only counts here if its note is held from before the tstamp or
# repeats the pitch of the previous note of its voice; otherwise that note is
# treated as any other voice. The suspension may be in the bass (2-3): e.g. tono
# 47, m. 46, where the guion holds A3 while tiple 2 moves C5-B4 into the second.

# humlib labels produced by the weak-dissonance branch
WEAK_DISSONANCE_LABELS = set('PpNnEeJjAaCcKkIiDdQqBbVvWwTt')
# Label of the suspended note -> label of its agent
SUSPENSION_AGENT_LABELS = {'s': 'g', 'o': 'g', 'S': 'G'}
EVENT_TAGS = {'note', 'rest', 'space', 'chord', 'mRest', 'mSpace', 'multiRest'}
LONG_DURATIONS = {'breve': Fraction(2), 'long': Fraction(4), 'maxima': Fraction(8)}
PNAMES = 'cdefgab'
EPS = 1e-4


def harm_label(harm):
    rend = harm.find(f".//{{{mei_ns}}}rend")
    el = rend if rend is not None else harm
    return (el.text or '').strip()


def set_harm_label(harm, label):
    rend = harm.find(f".//{{{mei_ns}}}rend")
    el = rend if rend is not None else harm
    el.text = label


def meter_units(root):
    """meter.unit in force at each <measure>, in document order."""
    unit, units = 4, {}
    for el in root.iter(f"{{{mei_ns}}}scoreDef", f"{{{mei_ns}}}staffDef",
                        f"{{{mei_ns}}}meterSig", f"{{{mei_ns}}}measure"):
        tag = ET.QName(el).localname
        if tag in ('scoreDef', 'staffDef') and el.get('meter.unit'):
            unit = int(el.get('meter.unit'))
        elif tag == 'meterSig' and el.get('unit'):
            unit = int(el.get('unit'))
        elif tag == 'measure':
            units[el] = unit
    return units


def layer_events(el, ratio=Fraction(1)):
    """Events of a layer in order, with the ratio of the enclosing <tuplet>s."""
    for child in el:
        if not isinstance(child.tag, str):
            continue
        tag = ET.QName(child).localname
        if tag in EVENT_TAGS:
            yield child, ratio
        elif tag == 'tuplet':
            num = int(child.get('num', '3'))
            numbase = int(child.get('numbase', '2'))
            yield from layer_events(child, ratio * Fraction(numbase, num))
        else:
            yield from layer_events(child, ratio)


def event_duration(ev, ratio):
    """Duration in whole notes, or None when it cannot be worked out."""
    if ev.get('grace'):
        return Fraction(0)
    dur = ev.get('dur')
    if dur in LONG_DURATIONS:
        base = LONG_DURATIONS[dur]
    elif dur and dur.isdigit():
        base = Fraction(1, int(dur))
    else:
        return None
    total, add = base, base
    for _ in range(int(ev.get('dots', '0'))):
        add /= 2
        total += add
    return total * ratio


def diatonic(note):
    return int(note.get('oct')) * 7 + PNAMES.index(note.get('pname'))


def note_spans(measure, unit):
    """Per staff: list of (start, end, [diatonic pitches]) in beats (tstamp,
    starting at 1), rests included with no pitches. A staff with a layer that
    cannot be measured is left out."""
    spans = {}
    for staff in measure.findall(f"{{{mei_ns}}}staff"):
        lst = []
        for layer in staff.findall(f"{{{mei_ns}}}layer"):
            pos = Fraction(0)
            for ev, ratio in layer_events(layer):
                d = event_duration(ev, ratio)
                if d is None:
                    lst = None
                    break
                notes = ([ev] if ET.QName(ev).localname == 'note' else
                         ev.findall(f"{{{mei_ns}}}note") if ET.QName(ev).localname == 'chord' else [])
                pitches = [diatonic(n) for n in notes if n.get('pname') and n.get('oct')]
                if d > 0:
                    lst.append((1 + float(pos * unit), 1 + float((pos + d) * unit), pitches))
                pos += d
            if lst is None:
                break
        if lst is not None:
            spans[staff.get('n')] = lst
    return spans


def is_dissonant(a, b, lowest):
    """humlib's criterion: 2nds and 7ths, and 4ths over the lowest sounding note."""
    low, high = min(a, b), max(a, b)
    ic = (high - low) % 7
    return ic in (1, 6) or (ic == 3 and low == lowest)


def is_held(staff, t, spans, prev_spans):
    """True if the note of `staff` sounding at tstamp `t` was already sounding
    before `t`, or is attacked at `t` repeating a pitch of the previous event of
    its staff (looked for in the previous measure if it starts the measure)."""
    lst = spans.get(staff, [])
    current = [(on, end, ps) for (on, end, ps) in lst if on - EPS <= t < end - EPS and ps]
    if not current:
        return False
    on, _, pitches = current[0]
    if on < t - EPS:
        return True
    previous = [ps for (o, end, ps) in lst if abs(end - on) < EPS]
    if not previous and abs(on - 1) < EPS and prev_spans and prev_spans.get(staff):
        previous = [max(prev_spans[staff], key=lambda ev: ev[1])[2]]
    return bool(previous) and bool(set(previous[-1]) & set(pitches))


def correct_suspension_agents(measure, unit, prev_measure=None, prev_unit=4):
    """Relabel, in the <harm>s of one measure of verovio's analysis, the
    suspension agents labelled as weak dissonances (see the comment above).
    Returns the list of corrections made."""
    by_tstamp = {}
    for harm in measure.findall(f".//{{{mei_ns}}}harm"):
        if harm.find(f"{{{mei_ns}}}fb") is not None:
            continue
        by_tstamp.setdefault(harm.get('tstamp'), []).append(harm)

    spans, corrections = None, []
    for tstamp, harms in by_tstamp.items():
        suspended = [h for h in harms if harm_label(h) in SUSPENSION_AGENT_LABELS]
        if not suspended or tstamp is None:
            continue
        if spans is None:
            spans = note_spans(measure, unit)
            prev_spans = note_spans(prev_measure, prev_unit) if prev_measure is not None else None
        t = float(tstamp)
        suspended = [h for h in suspended if is_held(h.get('staff'), t, spans, prev_spans)]
        if not suspended:
            continue
        sounding = {st: [p for (on, end, ps) in lst if on - EPS <= t < end - EPS for p in ps]
                    for st, lst in spans.items()}
        attacked = {st: [p for (on, end, ps) in lst if abs(on - t) < EPS for p in ps]
                    for st, lst in spans.items()}
        all_pitches = [p for ps in sounding.values() for p in ps]
        if not all_pitches:
            continue
        lowest = min(all_pitches)
        suspended_staves = {h.get('staff') for h in suspended}

        for harm in harms:
            old = harm_label(harm)
            staff = harm.get('staff')
            notes = attacked.get(staff)
            if old not in WEAK_DISSONANCE_LABELS or not notes:
                continue
            partners = [h for h in suspended if h.get('staff') != staff and
                        any(is_dissonant(x, y, lowest)
                            for x in notes for y in sounding.get(h.get('staff'), []))]
            if not partners:
                continue
            if any(is_dissonant(x, y, lowest)
                   for st, ps in sounding.items()
                   if st != staff and st not in suspended_staves
                   for x in notes for y in ps):
                continue
            new = SUSPENSION_AGENT_LABELS[harm_label(partners[0])]
            set_harm_label(harm, new)
            corrections.append((staff, tstamp, old, new, partners[0].get('staff')))
    return corrections


def measures_of(root, mdiv=None):
    """The measures to merge, restricted to a single <mdiv> when asked for.

    mdivs are numbered 1-based over those that hold measures, the same set the
    caller (add_dissonant_analysis.sh) analyses one at a time. Returns None when
    the index is out of range; falls back to the whole document for scores with
    no <mdiv>."""
    if mdiv is None:
        return root.findall(f".//{{{mei_ns}}}measure")
    mdivs = [md for md in root.findall(f".//{{{mei_ns}}}body/{{{mei_ns}}}mdiv")
             if md.find(f".//{{{mei_ns}}}measure") is not None]
    if not mdivs:
        return root.findall(f".//{{{mei_ns}}}measure")
    if not 1 <= mdiv <= len(mdivs):
        print(f"Error: no mdiv {mdiv} in the base file ({len(mdivs)} found)")
        return None
    return mdivs[mdiv - 1].findall(f".//{{{mei_ns}}}measure")


def process_mei_files(file1_path, file2_path, output_path, mdiv=None):

    ET.register_namespace('mei', mei_ns)
    ET.register_namespace('xml', xml_ns)

    try:
        tree1 = ET.parse(file1_path)
        tree2 = ET.parse(file2_path)
    except ET.ParseError as e:
        print(f"Error parsing MEI files: {e}")
        return False
    except FileNotFoundError as e:
        print(f"File not found: {e}")
        return False

    root1 = tree1.getroot()
    root2 = tree2.getroot()

    measures1 = measures_of(root1, mdiv)
    if measures1 is None:
        return False
    measures2 = root2.findall(f".//{{{mei_ns}}}measure")

    if len(measures1) != len(measures2):
        where = f" (mdiv {mdiv})" if mdiv else ""
        print(f"Error: Files have different number of measures. "
              f"File1{where}: {len(measures1)}, File2: {len(measures2)}")
        return False

    units = meter_units(root2)
    prev_measure2 = None

    # Paired by position, not by @n: fix_mei_measure_ns.xsl numbers the analysis
    # from 1, so the numbering only coincides for the first mdiv of a score.
    for measure1, measure2 in zip(measures1, measures2):
        # The figured bass of the source (<harm><fb>) is not part of the analysis
        harm_elements = [h for h in measure2.findall(f".//{{{mei_ns}}}harm")
                         if h.find(f"{{{mei_ns}}}fb") is None]

        if harm_elements:
            for staff, tstamp, old, new, sus_staff in correct_suspension_agents(
                    measure2, units.get(measure2, 4),
                    prev_measure2, units.get(prev_measure2, 4)):
                print(f"m. {measure1.get('n')}, staff {staff}, tstamp {tstamp}: "
                      f"'{old}' -> '{new}' (agent of the suspension in staff {sus_staff})")

            # The apparatus is selected by @type, both on the <app> and on the
            # reading: without it on the <app> score-viewer lists the analysis as
            # an editorial choice instead of handling it as a display option
            app = ET.Element(f"{{{mei_ns}}}app")
            app.set('type', 'dissonant_analysis')

            lem = ET.SubElement(app, f"{{{mei_ns}}}lem")
            rdg = ET.SubElement(app, f"{{{mei_ns}}}rdg")
            rdg.set('type', 'dissonant_analysis')
            
            for harm in harm_elements:
                harm_copy = copy_element_deep(harm, mei_ns)
                process_harm_element(harm_copy, mei_ns)
                rdg.append(harm_copy)
            
            measure1.append(app)

        prev_measure2 = measure2

    try:
        tree1.write(output_path, encoding='utf-8', xml_declaration=True)
        return True
    except Exception as e:
        print(f"Error writing output file: {e}")
        return False

def copy_element_deep(element, mei_ns):
    new_element = ET.Element(element.tag)
    new_element.attrib.update(element.attrib)
    new_element.text = element.text
    new_element.tail = element.tail
    
    for child in element:
        new_child = copy_element_deep(child, mei_ns)
        new_element.append(new_child)
    
    return new_element

def process_harm_element(harm, mei_ns):
    if f'{{{xml_ns}}}id' in harm.attrib:
        del harm.attrib[f'{{{xml_ns}}}id']
    
    if harm.get('place') == 'below':
        harm.set('place', 'above')
    
    for rend in harm.findall(f".//{{{mei_ns}}}rend"):
        if f'{{{xml_ns}}}id' in rend.attrib:
            del rend.attrib[f'{{{xml_ns}}}id']

        text = rend.text.strip()
        if text in disonancias_map:
            rend.set('label', disonancias_map[text])

        # Unresolved dissonances are rendered in red
        if text and text in ['z', 'Z']:
            rend.set('color', 'red')



def fix_pis(text):
    match = re.search(r'<mei\b', text)
    if not match:
        return text
    head = text[:match.start()]
    body = text[match.start():]
    head = re.sub(r'(\?>)(?=<\?)', r'\1\n', head)
    return head + "\n" + body


def main():
    parser = argparse.ArgumentParser(
        description='Merge harm elements from one MEI file into another applying some tweaks for dissonance visualization'
    )
    parser.add_argument('file1', help='First MEI file (base file)')
    parser.add_argument('file2', help='Second MEI file (harm elements source)')
    parser.add_argument('output', help='Output MEI file path')
    parser.add_argument('--mdiv', type=int, default=None,
                        help='Merge into this mdiv of the base file (1-based, '
                             'counting only mdivs with measures). By default '
                             'the whole file is matched at once.')

    args = parser.parse_args()

    success = process_mei_files(args.file1, args.file2, args.output, args.mdiv)
    if success:
        with open(args.output, 'r', encoding='utf-8') as f:
            xmltext = f.read()
        fixed_xmltext = fix_pis(xmltext)
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(fixed_xmltext)
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
