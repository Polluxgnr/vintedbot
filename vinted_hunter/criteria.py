"""Precise searches, without needing the AI.

"pull lacoste bleu marine taille M très bon état moins de 25 €" becomes hard filters (words, size, colour,
condition, price). parse_request() reads the sentence, mismatch() checks a listing against it, and unknowns()
says what the seller left out, so the card can tell the user what to verify."""

from __future__ import annotations

import re

from .models import Condition, Listing, SearchSpec
from .niches import normalize

# ------------------------------------------------------------------ vocabulary
# Wishes about the item -> (trigger in the request, must match, must not match, label). Normalized text.
QUALITIES: list[tuple[str, str | None, str | None, str]] = [
    (r"logo graphique|graphic (?:logo|tee|print)|gros logo|big logo|logo imprime|printed logo|"
     r"(?<!carte )(?<!roman )(?<!tablette )(?<!cartes )\bgraphique",
     r"logo|graphi\w*|print\w*|imprim\w*|motif|dessin|illustration", None, "logo graphique"),
    (r"unicolore?s?|\buni\b|\bplain\b|solid colou?r|une seule couleur|single colou?r|juste le logo|only the logo|"
     r"logo seulement|seulement le logo",
     None, r"\bray(?:e|ee|es|ees|ure|ures)\b|stripe\w*|carreau\w*|motifs?\b|pattern\w*|camo\w*|multicolor\w*|all ?over|"
           r"imprime all|print all|tie ?dye|leopard|fleur\w*|floral", "unicolore"),
    (r"\bpacks?\b|\blots?\b|multipack", r"\bpacks?\b|\blots?\b|\bx ?\d\b|\d ?x\b|\d paires|multipack|boite",
     None, "pack / lot"),
    (r"\bvintage\b|\b90s\b|annees 90", r"vintage|90s|90 s|annees 90|retro|y2k|old ?school", None, "vintage"),
    (r"avec (?:sa )?boite|with box|boite d origine|en boite", r"boite|box|complet\w*|emball\w*", None, "avec boîte"),
    (r"sans defaut|no flaws?|parfait etat", None, r"tache\w*|trou\w*|defaut\w*|accroc\w*|usure", "sans défaut"),
]

# Same product, every way sellers write it across Europe. The first word is the one searched.
SYNONYMS: list[str] = [
    r"t ?shirts?|tees?|tee ?shirts?|maglietta|camiseta",
    r"pulls?|pullovers?|sweaters?|jumpers?|maglion\w+|jerseis?|truien?|pullis?|tricot\w*|knit\w*|mailles?|gilets?",
    r"sweats?|sweat ?shirts?|hoodies?|felp\w+|sudaderas?|capuches?|crewnecks?",
    r"vestes?|jackets?|jacken?|giacc\w+|chaquetas?|blousons?|jas|jassen",
    r"manteaux?|coats?|mantel|cappott\w+|abrigos?|parkas?",
    r"doudounes?|puffers?|down jacket|piumin\w+|plumas|daunenjacke",
    r"chaussettes?|socks?|socken|calz\w+|calcetin\w*|sokken",
    r"boxers?|calecons?|boxershorts?|trunks?|slips?|sous vetements?|underwear|briefs?",
    r"pantalons?|pants|trousers|hosen?|pantalon\w*|broek|chinos?|cargo",
    r"jeans?|denim",
    r"chemises?|shirts?|hemd|camici\w+|camisas?|overhemd",
    r"polos?",
    r"shorts?|bermudas?|pantaloncin\w+",
    r"chaussures?|shoes?|baskets?|sneakers?|schuhe|scarpe|zapatillas?|zapatos|schoenen",
    r"trenchs?|trench ?coats?|impers?|impermeables?",
    r"costumes?|blazers?|smokings?|anzug|abiti?|trajes?",
    r"survetements?|joggings?|tracksuits?|tuta|chandal|trainingsanzug",
    r"casquettes?|caps?|gorras?|cappellin\w+",
    r"bonnets?|beanies?|mutze",
    r"sacs?|bags?|borsa|borse|bolsos?|tasche|tas",
    r"robes?|dress\w*|kleid|vestit\w+|vestidos?|jurk",
    r"montres?|watch\w*|uhr|orologi\w*|relojs?|horloge",
    r"lunettes?|sunglasses|occhiali|gafas",
    r"manettes?|controllers?|mandos?|joypads?|dualsense|dualshock",
]
_SYN = [re.compile(rf"^(?:{p})$") for p in SYNONYMS]
_SYN_IN = [re.compile(rf"\b(?:{p})\b") for p in SYNONYMS]

# key -> (label, how it is written in the request and in listings)
COLORS: dict[str, tuple[str, str]] = {
    "marine": ("bleu marine", r"bleu (?:marine|fonce|nuit)|marine|navy|dark blue|dunkelblau|blu scuro|azul marino"),
    "turquoise": ("turquoise", r"turquoise|turchese|turquesa|turkis"),
    "bordeaux": ("bordeaux", r"bordeaux|burgundy|weinrot|granate|bourgogne"),
    "kaki": ("kaki", r"kaki|khaki|vert (?:olive|militaire)|olive"),
    "noir": ("noir", r"noire?s?|black|schwarz\w*|ner[oaie]|negr[oa]s?|zwart\w*"),
    "blanc": ("blanc", r"blancs?|blanches?|white|weiss\w*|bianc\w+|blanc[oa]s?|wit|witte"),
    "gris": ("gris", r"gris\w*|gr[ea]y|grau\w*|grigi\w*|grijs\w*|anthracite"),
    "bleu": ("bleu", r"bleue?s?|blue|blau\w*|blu|azul\w*|blauw\w*|azzurr\w+"),
    "rouge": ("rouge", r"rouges?|red|rot|rote|ross[oaie]|roj[oa]s?|rood"),
    "vert": ("vert", r"verte?s?|green|grun\w*|verdi?|verdes?|groen\w*"),
    "jaune": ("jaune", r"jaunes?|yellow|gelb\w*|giall\w+|amarill\w+|geel"),
    "orange": ("orange", r"oranges?|arancion\w*|naranja|oranje"),
    "rose": ("rose", r"roses?|pink|rosa"),
    "violet": ("violet", r"violet\w*|purple|lila\w*|viola|morad\w+|mauve"),
    "marron": ("marron", r"marrons?|bruns?|brunes?|brown|braun\w*|marron\w*|bruin|camel|cognac"),
    "beige": ("beige", r"beiges?|sable|ecrus?|cremes?|cream|creme|ivoire"),
    "argent": ("argenté", r"argentee?s?|silver|silber\w*|plateado"),
    "dore": ("doré", r"doree?s?|gold\w*|dorado|dorat\w+"),
}
_COLOR_RX = {k: re.compile(rf"\b(?:{p})\b") for k, (_, p) in COLORS.items()}
_COLOR_PARENT = {"marine": "bleu", "bordeaux": "rouge", "kaki": "vert", "turquoise": "bleu"}

_BOOK = re.compile(r"\b(?:livres?|romans?|bd|bandes? dessinees?|mangas?|comics?|books?|novels?|essais?|biographies?|"
                   r"isbn|editions? de poche|format poche|tomes?|libros?|libri|buch|bucher)\b")
_POCKET = re.compile(r"\bpoche\b")          # "stephen king ça poche", unless a garment is named
# Shoes sold by model name: "dunk low 43" gives a size.
_SHOES = re.compile(r"\b(?:dunk|jordan|air max|air force|samba|gazelle|spezial|campus|converse|chuck|vans|martens|new balance|"
                    r"asics|salomon|birkenstock|timberland|puma|onitsuka|yeezy)\b")
# Words the user says but sellers rarely write: they never disqualify a listing.
_GENERIC = re.compile(r"^(?:appareils?|photos?|argentique|numerique|casques?|ecouteurs?|consoles?|telephones?|smartphones?|"
                      r"baskets?|sneakers?|chaussures?|bottines?|bottes?|maillots?|ordinateurs?|portables?|enceintes?|"
                      r"main|jeux?|video|montres?|lunettes?|pointure|pas|t|as|ai|ce|cette|mon|ma|on|dans|voila|stp|svp|"
                      r"bonjour|salut|recherche|cherches?|veux|voudrais|trouver|achete|besoin|genre|type|style|modele)$")
# Details that matter but are often left out: absent = "à vérifier" on the card, never a rejection.
_QUALIFIER = re.compile(r"^(?:laine|merinos|coton|lin|soie|cachemire|cuir|velours|daim|nylon|polyester|fleurie?s?|imprimee?s?|"
                        r"slim|fit|regular|oversize|ample|droit|court|longue?s?|col|rond|roule|zippe|capuche|brodee?s?|"
                        r"complete?s?|collector|scellee?s?|original\w*|authentique|officiel|edition|limitee|luxe|"
                        r"homme|femme|hommes|femmes|unisexe|mixte|men|women|mens|womens)$")
_GENDER = {"homme": re.compile(r"\b(?:hommes?|men|mens)\b"), "femme": re.compile(r"\b(?:femmes?|women|womens)\b"),
           "enfant": re.compile(r"\b(?:enfants?|bebe|garcon|fille|kids?|junior)\b")}
_GAME = re.compile(r"\b(?:jeux?|games?|pokemon)\b")
_NOT_BOOK = re.compile(r"\b(?:jouets?|puzzles?|dvd|blu ?ray|films?|deguisements?|costumes?|t ?shirts?|pyjamas?|figurines?|"
                       r"jeux video|peluches?|mugs?|posters?)\b")
_FORMATS = {"poche": r"poche|pocket|paperback", "broche": r"broche|grand format", "relie": r"relie|hardcover|cartonne"}
_ISBN = re.compile(r"\b97[89](?:[ -]?\d){10}\b")

# ------------------------------------------------------------------ request grammar (on _prep()ared text)
_NUM = r"(\d+(?:p\d+)?)"
_EUR = r"(?: ?(?:euros?|eur|e|balles))"
_NOT_UNIT = r"(?!p?\d| ?(?:go|gb|to|tb|cm|mm|ans?|mois|pages|w\b|h\b|kg|g\b|%|pouces))"
_RANGE_RX = re.compile(rf"\b(?:entre|de|between) {_NUM}{_EUR}? (?:et|a|and|to) {_NUM}{_EUR}\b")
_PRICE_MAX_RX = [
    re.compile(rf"\b(?:a )?(?:moins de|sous(?: les)?|under|below|max(?:imum)?|jusqu a|budget(?: max(?:imum)?)?(?: de)?|"
               rf"pas plus de|inferieur a){_EUR}? {_NUM}{_NOT_UNIT}{_EUR}?\b"),
    re.compile(rf"\b{_NUM}{_NOT_UNIT}{_EUR}? (?:max(?:imum)?|et moins|or less|grand max)\b"),
    re.compile(rf"\b(?:a |pour )?{_NUM}{_EUR}\b"),
]
_PRICE_MIN_RX = re.compile(rf"\b(?<!pas )(?:plus de|au moins|over|above|min(?:imum)?|a partir de) {_NUM}{_EUR}\b")
_LETTER_SIZE = r"(xxs|xs|s|m|l|xl|xxl|xxxl|2xl|3xl)"
_SIZE_RX = [
    re.compile(rf"\b(?:tailles?|sizes?|pointures?|t) (?:{_LETTER_SIZE})\b(?: ?(?:ou|or|/|et) {_LETTER_SIZE}\b)?"),
    re.compile(r"\b(?:tailles?|sizes?|pointures?) (?:eu |fr |w)?(\d{1,2}(?:p5)?)(?: [12]/3)?\b(?: ?(?:ou|or|/|et) (\d{1,2}(?:p5)?)\b)?"),
    re.compile(r"\b(w\d{2})\b(?: ?/? ?(l\d{2})\b)?"),
]
_BARE_SIZE = re.compile(r"(?<![\w'’-])(XXS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL)(?![\w'’-])")   # "polo Lacoste M": capitals only
_GOOD_UP = [Condition.NEW_WITH_TAGS, Condition.NEW, Condition.VERY_GOOD]
_CONDITIONS = [
    (r"(?:super|tres|very|excellent) (?:bon|good) etat|very good(?: condition)?|excellente? (?:etat|condition)|"
     r"comme (?:neuf|neuve|new)|quasi neuf|like new|tbe\b", _GOOD_UP),
    (r"\bbon etat\b|good condition", [*_GOOD_UP, Condition.GOOD]),
    (r"etat (?:satisfaisant|correct)|peu importe l etat|tout etat|any condition", []),
    (r"(?:neufs?|neuves?|new) avec (?:l )?etiquettes?|new with tags|\bnwt\b", [Condition.NEW_WITH_TAGS]),
    (r"(?:etat )?\bneufs?\b|\bneuves?\b|\bnew\b(?! (?:balance|era|york|order|rock|look))|jamais (?:porte|utilise|lu)\w*|"
     r"never worn", [Condition.NEW_WITH_TAGS, Condition.NEW]),
]
_PERSONAL = re.compile(r"\bpour moi\b|\bperso(?:nnel\w*)?\b|\bfor me\b|for myself|me porter|mon usage|\bma taille\b|\bmy size\b")
_ALERT = re.compile(r"\balertes?\b|\bpreviens(?: moi)?\b|\bnotify\b|alert me|\bsurveille\b|\bdes qu\w*|as soon as|en continu")
_FILLER = re.compile(
    r"\b(?:je (?:veux|cherche|voudrais|recherche)|i want|looking for|(?:trouve|mets|cree|alerte|previens|dis) moi|find me|"
    r"mets|cree|quand|si|il y a|y a|toutes?|tous|tout|all|des|les|un|une|de|du|d|en|avec|with|et|and|ou|or|qui|that|sont|"
    r"are|me|moi|pour|for|myself|etat|condition|alertes?|previens|notify|alert|surveille|seulement|le|la|l|the|a|an|sur|vinted|couleur|color|colour|taille|size|prix|marque|brand|"
    r"annonces?|articles?|of|in|au|aux|je|cherche|budget|max|maximum|euros?|s|j|qu)\b")
_STOP = set("the and les des une aux sur par son ses est qui que".split())


def _prep(text: str) -> str:
    """Normalize while keeping what normalize() would destroy: €, <, >, decimals and thousands."""
    t = (text or "").replace("€", " euros ").replace("<", " moins de ").replace(">", " plus de ")
    t = re.sub(r"(\d)[\s  ](\d{3})(?=\s*(?:euros?|eur|e)\b)", r"\1\2", t)     # 1 500 euros
    t = re.sub(r"(\d)[.,](\d)", r"\1p\2", t)                                             # 42,5 / 9,50
    return normalize(t.replace("'", " ").replace("’", " "))


def _num(s: str) -> float:
    return float(s.replace("p", "."))


def _canon(text: str) -> str:
    """One spelling for capacities: "128 Go", "128GB", "128go" -> "128go"."""
    return re.sub(r"\b(\d+) ?(go|gb|to|tb)\b", lambda m: m.group(1) + {"gb": "go", "tb": "to"}.get(m.group(2), m.group(2)),
                  normalize(text))


def parse_request(text: str) -> dict:
    """Sentence -> filters. Everything that is not a constraint stays in `query`, whose words are then required."""
    out: dict = {"must": [], "must_not": [], "labels": [], "sizes": [], "conditions": [], "colors": [], "require": [],
                 "price_min": None, "price_max": None}
    isbn = _ISBN.search(text or "")
    t = _prep(text)
    rest = t
    clothes = any(rx.search(t) for rx in _SYN_IN) or bool(_SHOES.search(t))
    book = bool(isbn or _BOOK.search(t) or (_POCKET.search(t) and not clothes))
    out["kind"] = "book" if book else None

    def take(m: re.Match) -> None:
        nonlocal rest
        rest = rest.replace(m.group(0), " ", 1)

    out["goal"] = "personal" if _PERSONAL.search(t) else "resell"
    out["watch"] = bool(_ALERT.search(t))
    rest = _ALERT.sub(" ", _PERSONAL.sub(" ", rest))

    if isbn:
        digits = re.sub(r"\D", "", isbn.group(0))
        out.update(query=digits, isbn=digits, labels=[f"ISBN {digits}"])
        rest = rest.replace(_prep(isbn.group(0)), " ")

    if m := _RANGE_RX.search(rest):
        out["price_min"], out["price_max"] = _num(m.group(1)), _num(m.group(2))
        take(m)
    if m := _PRICE_MIN_RX.search(rest):
        out["price_min"] = _num(m.group(1))
        take(m)
    for rx in _PRICE_MAX_RX:
        if out["price_max"] is None and (m := rx.search(rest)):
            out["price_max"] = _num(m.group(1))
            take(m)

    if book:
        if m := re.search(r"\b(?:tomes?|volumes?|vol|t) ?(\d{1,3})\b", rest):
            n = int(m.group(1))
            out["must"].append(rf"\b(?:tomes?|t|vol(?:ume)?s?|n|numero)? ?0*{n}\b")
            out["labels"].append(f"tome {n}")
            take(m)
        for key, rx in _FORMATS.items():
            if m := re.search(rf"\b(?:(?:edition|format|en) )*(?:de )?(?:{rx})\b", rest):
                out["must"].append(rf"\b(?:{rx})\b")
                out["labels"].append({"poche": "poche", "broche": "broché", "relie": "relié"}[key])
                take(m)
        if m := re.search(r"\b(?:en|in) (?:anglais|english)\b|\bversion anglaise\b", rest):
            out["must"].append(r"\banglais\w*|\benglish\b|\bvo\b")
            out["labels"].append("en anglais")
            take(m)
        elif m := re.search(r"\b(?:en|in) (?:francais|french)\b|\bversion francaise\b", rest):
            out["must_not"].append(r"\b(?:en anglais|english|in inglese|en ingles|auf deutsch)\b")
            out["labels"].append("en français")
            take(m)
    else:
        for rx in _SIZE_RX:
            while m := rx.search(rest):
                out["sizes"] += [g.upper().replace("P", ".") for g in m.groups() if g]
                take(m)
        if not out["sizes"] and (m := _BARE_SIZE.search(text or "")):
            out["sizes"].append(m.group(1))
            rest = re.sub(rf"\b{m.group(1).lower()}\b", " ", rest, count=1)
        if not out["sizes"] and clothes and (m := re.search(r"\b(3[4-9]|4\d|50)(p5)?(?: [12]/3)?\b(?! ?(?:euros?|eur|e|ans)\b)", rest)):
            out["sizes"].append(m.group(1) + (".5" if m.group(2) else ""))        # "dunk low 43", "costume 48"
            take(m)

    for rx, conds in _CONDITIONS:
        if m := re.search(rx, rest):
            out["conditions"] = [c.value for c in conds]
            take(m)
            break

    if not book and not _GAME.search(t):              # "Pokémon Rouge", "Le Rouge et le Noir" are names
        for key, rx in _COLOR_RX.items():
            if m := rx.search(rest):
                out["colors"].append(key)
                take(m)

    for trigger, must, must_not, label in QUALITIES if not book else []:
        if m := re.search(trigger, rest):
            if label != "pack / lot":                 # "pack" also belongs in the search itself
                take(m)
            if must:
                out["must"].append(must)
            if must_not:
                out["must_not"].append(must_not)
            out["labels"].append(label)

    if book:
        rest = _BOOK.sub(" ", rest)
    rest = re.sub(r"\b(?:tee ?shirts?|t ?shirts?|tees?)\b", " t-shirt ", rest)
    words = re.sub(r"\s+", " ", _FILLER.sub(" ", rest.replace("t-shirt", "tXshirt"))).strip().replace("tXshirt", "t-shirt")
    words = re.sub(r"(\d)p(\d)", r"\1.\2", words)
    out["gender"] = next((g for g, rx in _GENDER.items() if rx.search(t)), None) if not book else None
    tokens = [w for w in _canon(words).split() if (len(w) > 1 or w.isdigit()) and w not in _STOP
              and not re.fullmatch(r"packs?|lots?|multipack", w)]
    if book:
        out["require"] = tokens
    else:
        detail = _QUALIFIER.match if clothes else re.compile(r"^(?:homme|femme)s?$").match       # "ps5 slim" is a model
        core = [w for w in tokens if not _GENERIC.match(w) and not detail(w)]
        out["prefer"] = [w for w in tokens if detail(w) and w not in ("homme", "femme", "hommes", "femmes")]
        # "casque" alone is a real request; "casque sony xm5" is found under "Sony XM5".
        out["require"] = core if len(core) >= 2 else core + [w for w in tokens if _GENERIC.match(w) and len(w) > 3]
        if core and tokens != core:
            drop = {w for w in tokens if w not in out["require"]}
            words = " ".join(w for w in words.split() if _canon(w) not in drop) or words
        words = " ".join(w for w in words.split() if not re.fullmatch(r"pas|t|as|ai|ce|cette|mon|ma|on|dans|voila|stp|svp", w))
    if not isbn:
        out["query"] = words or normalize(text)
    return out


def apply_to_spec(spec: SearchSpec, parsed: dict) -> SearchSpec:
    spec.price_min = spec.price_min or parsed.get("price_min")
    spec.price_max = spec.price_max or parsed.get("price_max")
    if parsed.get("conditions") and not spec.conditions:
        spec.conditions = [Condition(c) for c in parsed["conditions"]]
    if parsed.get("sizes"):
        spec.sizes = list(dict.fromkeys(spec.sizes + parsed["sizes"]))
    for field in ("must", "must_not", "labels", "colors", "require", "prefer"):
        setattr(spec, field, list(dict.fromkeys(getattr(spec, field) + parsed.get(field, []))))
    spec.kind = spec.kind or parsed.get("kind")
    spec.isbn = spec.isbn or parsed.get("isbn")
    spec.gender = spec.gender or parsed.get("gender")
    if parsed.get("goal") == "personal":
        spec.goal = "personal"
    return spec


def is_precise(spec: SearchSpec) -> bool:
    """The user said exactly what they want: their criteria decide, not the resale margin."""
    return bool(spec.goal == "personal" or spec.kind or spec.isbn or spec.sizes or spec.colors or spec.must
                or spec.must_not or (spec.query and spec.price_max))


# ------------------------------------------------------------------ checks
def _size_tokens(size: str) -> set[str]:
    return {t.replace("p", ".") if re.fullmatch(r"\d+p\d+", t) else t for t in re.findall(r"[a-z0-9]+", _prep(size))}


def _size_ok(size: str, wanted: list[str]) -> bool:
    have = _size_tokens(size)
    # "W32 L34": both must match. "M ou L": either one.
    groups = [[s.lower() for s in wanted if re.fullmatch(p, s, re.I)] for p in (r"w\d+", r"l\d+", r"(?![wl]\d).+")]
    return all(any(s in have or s.lstrip("wl") in have for s in g) for g in groups if g)


def _stem(w: str) -> str:
    """Drop a plural mark: "bottes" -> "botte", but "boss" stays."""
    return w[:-1] if len(w) > 3 and w[-1] in "sx" and w[-2] != "s" else w


def _has_word(word: str, text: str, squeezed: str) -> bool:
    w = normalize(word)
    for rx, inside in zip(_SYN, _SYN_IN):
        if rx.match(w):
            return bool(inside.search(text))
    if re.search(rf"\b{re.escape(_stem(w))}(?:s|x|es)?\b", text):
        return True
    return len(w) >= 4 and any(c.isdigit() for c in w) and w.replace(" ", "") in squeezed     # "xm5" / "xm 5"


def _text(listing: Listing) -> str:
    tr = listing.translation or {}
    return _canon(f"{listing.title} {listing.brand or ''} {listing.description or ''} "
                  f"{tr.get('title', '')} {tr.get('text', '')} {' '.join(listing.attrs.values())}")


def missing_words(listing: Listing, spec: SearchSpec) -> list[str]:
    text = _text(listing)
    squeezed = text.replace(" ", "")
    return [w for w in spec.require if not _has_word(w, text, squeezed)]


def _colors_in(text: str) -> set[str]:
    found = {k for k, rx in _COLOR_RX.items() if rx.search(text)}
    if "marine" in found and not re.search(r"\b(?:bleue?s?|blue)\b(?! (?:marine|fonce|nuit))", text):
        found.discard("bleu")
    return found


def _color_ok(listing: Listing, wanted: list[str]) -> bool | None:
    """True / False, or None when neither Vinted nor the seller gives a colour."""
    official = _colors_in(normalize(listing.color or ""))
    text = _colors_in(_text(listing))
    accepted = set(wanted) | ({"marine", "turquoise"} if "bleu" in wanted else set())
    if (official | text) & accepted:
        return bool(official & (accepted | {_COLOR_PARENT.get(w, w) for w in wanted})) if official else True
    if official:
        return bool(official & {_COLOR_PARENT[w] for w in wanted if w in _COLOR_PARENT}) and not text
    return False if text else None


def mismatch(listing: Listing, spec: SearchSpec | None) -> str | None:
    """Why a listing breaks the user's criteria (None = it fits). Before the item page is read, only what the
    search page already proves counts; once the description is known, every criterion does."""
    if not spec:
        return None
    if spec.price_max and listing.price > spec.price_max + 0.005:
        return f"{listing.price:g} € > {spec.price_max:g} €"
    if spec.price_min and listing.price < spec.price_min:
        return f"{listing.price:g} € < {spec.price_min:g} €"
    if spec.conditions and listing.condition is not Condition.UNKNOWN and listing.condition not in spec.conditions:
        return f"état « {listing.condition.label} »"
    if spec.sizes and listing.size and not _size_ok(listing.size, spec.sizes):
        return f"taille {listing.size} ≠ {'/'.join(spec.sizes)}"
    text = _text(listing)
    for rx in spec.must_not:
        if re.search(rx, text):
            return "critère exclu dans l'annonce"
    if spec.colors and _color_ok(listing, spec.colors) is False:
        return f"couleur ≠ {color_label(spec.colors)}"
    if spec.gender and (section := normalize(listing.category or "").split(" ")[0].rstrip("s")) in _GENDER \
            and section != spec.gender:
        return f"rayon {section}"
    if spec.kind == "book" and _NOT_BOOK.search(normalize(f"{listing.title} {listing.category or ''}")):
        return "pas un livre"
    if spec.isbn and (isbn := re.sub(r"\D", "", listing.attrs.get("ISBN", ""))) and isbn != spec.isbn:
        return f"ISBN {isbn}"
    lost = missing_words(listing, spec)
    known = listing.details_loaded or bool(listing.description)
    if spec.require:
        # A long book title is rarely copied in full: one word may be missing out of four or more.
        slack = 1 if spec.kind == "book" and len(spec.require) >= 4 else 0
        if (known and len(lost) > slack) or (not known and len(lost) > len(spec.require) / 2):
            return "absent de l'annonce : " + ", ".join(lost)
    if known:
        for rx in spec.must:
            if not re.search(rx, text):
                return "critère demandé absent de l'annonce"
    return None


def unknowns(listing: Listing, spec: SearchSpec) -> list[str]:
    """Criteria the seller did not give: the listing passes, the card says what to check."""
    out = []
    if spec.sizes and not listing.size:
        out.append("taille")
    if spec.colors and _color_ok(listing, spec.colors) is None:
        out.append("couleur")
    if spec.conditions and listing.condition is Condition.UNKNOWN:
        out.append("état")
    text = _text(listing)
    out += [w for w in spec.prefer if not _has_word(w, text, text.replace(" ", ""))]
    if spec.isbn and spec.isbn not in re.sub(r"[ -]", "", _text(listing)):
        out.append("ISBN")
    return out


def color_label(colors: list[str]) -> str:
    return "/".join(COLORS[c][0] if c in COLORS else c for c in colors)
