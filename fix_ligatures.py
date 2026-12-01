"""Repair 'fi', 'fl', 'ff', 'ffi', 'ffl' ligatures that PDF extraction split from their words.

Handles gaps on both sides ('o ffi ce', 'de fi cit') and on one side ('offi ce', 'defi cit').
Usage: python fix_ligatures.py [--write] [quizzes_dir]
"""
import json, re, sys, collections
from pathlib import Path
from spellchecker import SpellChecker

LIG = r"(?:ffi|ffl|fi|fl|ff)"
spell = SpellChecker()
EXTRA_OK = {"microfinance", "pfizer", "bifidobacterium", "kaifi", "hafiz", "rafi", "sufi", "sufis",
            "garfield", "riboflavin", "macclesfield", "hagfish", "hagfishes", "microfinancing"}

def known(w):
    wl = w.lower()
    return wl in EXTRA_OK or wl in spell

changes = collections.Counter()
unresolved = collections.Counter()

# Exact repairs for names, truncated text and cases a dictionary cannot decide.
OVERRIDES = [
    ("Su fi tr aditions", "Sufi traditions"), ("Su fi t omb", "Sufi tomb"),
    ("Kai fi A zmi", "Kaifi Azmi"), ("Kaa fi an", "Kaafian"), ("Su fi ana", "Sufiana"),
    ("Tau fi q", "Taufiq"), ("Zul fi qar", "Zulfiqar"), ("Sha fi qur", "Shafiqur"), ("Sha fi qa", "Shafiqa"),
    ("Hag fi shes", "Hagfishes"), ("Maccles fi eld", "Macclesfield"), ("Micro fi nancing", "Microfinancing"),
    ("o ffi cinale", "officinale"), ("o ffi cio", "officio"), ("bona fi de", "bona fide"),
    ("'fi tkari.'", "'fitkari.'"), ("bene fi\u2026", "benefi\u2026"), ("signi fi\u2026", "signifi\u2026"),
    ("Aribo fl avinosis", "Ariboflavinosis"), ("Biomagni fi cation", "Biomagnification"),
    ("Tri fl uralin", "Trifluralin"), ("Humi fi cation", "Humification"), ("Al fi sols", "Alfisols"),
    ("ma fi c", "mafic"),
    ("Aribofl avinosis", "Ariboflavinosis"), ("cornifi ed", "cornified"), ("Rancidifi cation", "Rancidification"),
    ("hydrochlorofl uorocarbons", "hydrochlorofluorocarbons"), ("hexafl uoride", "hexafluoride"),
    ("perfl uorocarbons", "perfluorocarbons"), ("offi cio", "officio"), ("lithifi cation", "lithification"),
    ("ar tifi cial", "artificial"), ("Dafl a", "Dafla"),
]
OVERRIDE_RE = [(re.compile(r"(?<![A-Za-z])" + re.escape(a) + (r"(?![A-Za-z])" if a[-1].isalpha() else "")), b)
               for a, b in OVERRIDES]
OVERRIDE_RE += [(re.compile(r"\bSu fi\b"), "Sufi"), (re.compile(r"\bKa fi\b"), "Kafi"),
                (re.compile(r"\bRa fi\b"), "Rafi"), (re.compile(r"\bHa fi z\b"), "Hafiz")]

# gap on both sides: [left] LIG right
BOTH = re.compile(r"(?<![A-Za-z])(?:([A-Za-z]+) )?(" + LIG + r") (?=[A-Za-z])([A-Za-z]+)"
                  r"|(?<![A-Za-z])([A-Za-z]+) (" + LIG + r")(?![A-Za-z])")
# gap on one side: 'offi ce' (ligature stays on the left) and 'o ffice' (stays on the right)
LEFT_ATTACHED = re.compile(r"(?<![A-Za-z])([A-Za-z]*" + LIG + r") ([A-Za-z]+)(?![A-Za-z])")
RIGHT_ATTACHED = re.compile(r"(?<![A-Za-z])([A-Za-z]+) (" + LIG + r"[A-Za-z]+)(?![A-Za-z])")

def both(m):
    left, lig, right, left2, lig2 = m.groups()
    if lig2:
        cand = left2 + lig2
        if known(cand): changes[(m.group(0), cand)] += 1; return cand
        unresolved[m.group(0)] += 1; return m.group(0)
    options = []
    if left: options.append((left + lig + right, left + lig + right))
    options.append((lig + right, (left + " " if left else "") + lig + right))
    for word, out in options:
        if known(word):
            changes[(m.group(0), out)] += 1; return out
    unresolved[m.group(0)] += 1; return m.group(0)

def one_side(m):
    a, b = m.group(1), m.group(2)
    joined = a + b
    if known(joined) and not known(a):
        changes[(m.group(0), joined)] += 1; return joined
    return m.group(0)

def fix(text):
    for rx, b in OVERRIDE_RE: text = rx.sub(b, text)
    for _ in range(2): text = BOTH.sub(both, text)
    for _ in range(2):
        text = LEFT_ATTACHED.sub(one_side, text)
        text = RIGHT_ATTACHED.sub(one_side, text)
    return text

def walk(x):
    if isinstance(x, str): return fix(x)
    if isinstance(x, list): return [walk(i) for i in x]
    return x

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    write = "--write" in sys.argv
    folder = Path(args[0] if args else "quizzes")
    for path in sorted(folder.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not (isinstance(data, list) and all(isinstance(q, list) for q in data)): continue
        new = walk(data)
        if write and new != data:
            lines = ["["] + [json.dumps(q, ensure_ascii=False) + ("," if i < len(new) - 1 else "")
                             for i, q in enumerate(new)] + ["]"]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("APPLIED" if write else "DRY RUN", "-", sum(changes.values()), "repairs,", len(changes), "distinct")
    for (a, b), n in sorted(changes.items(), key=lambda kv: kv[0][1].lower()): print(f"{n:3} {a!r} -> {b!r}")
    for k, n in unresolved.items(): print("UNRESOLVED", n, repr(k))
