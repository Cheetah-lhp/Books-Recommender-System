"""Shared language normalization and Accept-Language parsing helpers."""

from __future__ import annotations

from collections.abc import Iterable

MISSING_LANGUAGE_VALUES = frozenset(
    {"", "--", "select...", "und", "unknown", "mul", "none", "null", "nan"}
)

# ISO 639-2 (B/T) -> ISO 639-1 mapping aligned with process/book_enrichment.py.
LANGUAGE_MAPPING: dict[str, str] = {
    "aar": "aa", "abk": "ab", "afr": "af", "aka": "ak", "alb": "sq", "amh": "am",
    "ara": "ar", "arg": "an", "arm": "hy", "asm": "as", "ava": "av", "ave": "ae",
    "aym": "ay", "aze": "az", "bak": "ba", "bam": "bm", "baq": "eu", "bel": "be",
    "ben": "bn", "bis": "bi", "bod": "bo", "bos": "bs", "bre": "br", "bul": "bg",
    "bur": "my", "cat": "ca", "ces": "cs", "cha": "ch", "che": "ce", "chi": "zh",
    "chu": "cu", "chv": "cv", "cor": "kw", "cos": "co", "cre": "cr", "cym": "cy",
    "cze": "cs", "dan": "da", "deu": "de", "div": "dv", "dut": "nl", "dzo": "dz",
    "ell": "el", "eng": "en", "epo": "eo", "est": "et", "eus": "eu", "ewe": "ee",
    "fao": "fo", "fas": "fa", "fij": "fj", "fin": "fi", "fra": "fr", "fre": "fr",
    "fry": "fy", "ful": "ff", "geo": "ka", "ger": "de", "gla": "gd", "gle": "ga",
    "glg": "gl", "glv": "gv", "gre": "el", "grn": "gn", "guj": "gu", "hat": "ht",
    "hau": "ha", "hbs": "sh", "heb": "he", "her": "hz", "hin": "hi", "hmo": "ho",
    "hrv": "hr", "hun": "hu", "hye": "hy", "ibo": "ig", "ice": "is", "ido": "io",
    "iii": "ii", "iku": "iu", "ile": "ie", "ina": "ia", "ind": "id", "ipk": "ik",
    "isl": "is", "ita": "it", "jav": "jv", "jpn": "ja", "kal": "kl", "kan": "kn",
    "kas": "ks", "kat": "ka", "kau": "kr", "kaz": "kk", "khm": "km", "kik": "ki",
    "kin": "rw", "kir": "ky", "kom": "kv", "kon": "kg", "kor": "ko", "kua": "kj",
    "kur": "ku", "lao": "lo", "lat": "la", "lav": "lv", "lim": "li", "lin": "ln",
    "lit": "lt", "ltz": "lb", "lub": "lu", "lug": "lg", "mac": "mk", "mah": "mh",
    "mal": "ml", "mao": "mi", "mar": "mr", "may": "ms", "mkd": "mk", "mlg": "mg",
    "mlt": "mt", "mon": "mn", "mri": "mi", "msa": "ms", "mya": "my", "nau": "na",
    "nav": "nv", "nbl": "nr", "nde": "nd", "ndo": "ng", "nep": "ne", "nld": "nl",
    "nno": "nn", "nob": "nb", "nor": "no", "nya": "ny", "oci": "oc", "oji": "oj",
    "ori": "or", "orm": "om", "oss": "os", "pan": "pa", "per": "fa", "pes": "fa",
    "pli": "pi", "pol": "pl", "por": "pt", "pus": "ps", "que": "qu", "roh": "rm",
    "ron": "ro", "rum": "ro", "run": "rn", "rus": "ru", "sag": "sg", "san": "sa",
    "scc": "sr", "scr": "hr", "sin": "si", "slk": "sk", "slo": "sk", "slv": "sl",
    "sme": "se", "smo": "sm", "sna": "sn", "snd": "sd", "som": "so", "sot": "st",
    "spa": "es", "sqi": "sq", "srd": "sc", "srp": "sr", "ssw": "ss", "sun": "su",
    "swa": "sw", "swe": "sv", "tah": "ty", "tam": "ta", "tat": "tt", "tel": "te",
    "tgk": "tg", "tgl": "tl", "tha": "th", "tib": "bo", "tir": "ti", "ton": "to",
    "tsn": "tn", "tso": "ts", "tuk": "tk", "tur": "tr", "twi": "tw", "uig": "ug",
    "ukr": "uk", "urd": "ur", "uzb": "uz", "ven": "ve", "vie": "vi", "vol": "vo",
    "wel": "cy", "wln": "wa", "wol": "wo", "xho": "xh", "yid": "yi", "yor": "yo",
    "zha": "za", "zho": "zh", "zul": "zu",
}


def normalize_language_code(value: str | None) -> str | None:
    """Normalize a raw language tag to lowercase ISO 639-1 (or base code)."""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in MISSING_LANGUAGE_VALUES or "," in raw:
        return None
    base = raw.replace("_", "-").split("-")[0].strip()
    if base in MISSING_LANGUAGE_VALUES:
        return None
    return LANGUAGE_MAPPING.get(base, base)


def normalize_language_list(values: Iterable[str | None] | None) -> list[str]:
    """Normalize and deduplicate a sequence of language codes while preserving order."""
    if not values:
        return []
    result: list[str] = []
    for value in values:
        code = normalize_language_code(value)
        if code and code not in result:
            result.append(code)
    return result


def parse_accept_language(header: str | None) -> list[str]:
    """Parse an HTTP Accept-Language header ordered by q-weight descending."""
    if not header or not str(header).strip():
        return []
    weighted: list[tuple[float, int, str]] = []
    for idx, part in enumerate(str(header).split(",")):
        piece = part.strip()
        if not piece:
            continue
        segments = [seg.strip() for seg in piece.split(";")]
        tag = segments[0]
        if tag == "*":
            continue
        q = 1.0
        for seg in segments[1:]:
            if seg.lower().startswith("q="):
                try:
                    q = float(seg[2:])
                except ValueError:
                    q = 0.0
        if q <= 0.0:
            continue
        code = normalize_language_code(tag)
        if code:
            weighted.append((-q, idx, code))
    weighted.sort()
    ordered: list[str] = []
    for _, _, code in weighted:
        if code not in ordered:
            ordered.append(code)
    return ordered


def language_variants(code: str) -> list[str]:
    """Return raw SQL-friendly variants (ISO 639-1 + mapped ISO 639-2 codes) for a language."""
    norm = normalize_language_code(code)
    if not norm:
        return []
    variants = [norm]
    for iso3, iso1 in LANGUAGE_MAPPING.items():
        if iso1 == norm and iso3 not in variants:
            variants.append(iso3)
    return variants
