"""Location inference for Kick streams.

Kick's API has no country field, so location is inferred, strongest signal first:
  1. high   - a flag emoji in the title, or a tag that names a country
  2. medium - a country name or [XX] code in the title
  3. low    - the stream language (country only when a language is mostly
              spoken in one country, otherwise just a region)
"""
import re

# ISO2: (name, region, aliases matched as whole words, lowercase)
COUNTRIES = {
    "US": ("United States", "North America", ["usa", "united states", "america", "murica"]),
    "CA": ("Canada", "North America", ["canada", "canadian"]),
    "MX": ("Mexico", "Latin America", ["mexico", "méxico", "mexicano", "mexicana"]),
    "AR": ("Argentina", "Latin America", ["argentina", "argentino", "arg"]),
    "BR": ("Brazil", "Latin America", ["brasil", "brazil", "brasileiro", "br"]),
    "CO": ("Colombia", "Latin America", ["colombia", "colombiano"]),
    "CL": ("Chile", "Latin America", ["chile", "chileno"]),
    "PE": ("Peru", "Latin America", ["peru", "perú", "peruano"]),
    "VE": ("Venezuela", "Latin America", ["venezuela", "venezolano"]),
    "UY": ("Uruguay", "Latin America", ["uruguay", "uruguayo"]),
    "EC": ("Ecuador", "Latin America", ["ecuador"]),
    "BO": ("Bolivia", "Latin America", ["bolivia"]),
    "PY": ("Paraguay", "Latin America", ["paraguay"]),
    "DO": ("Dominican Republic", "Latin America", ["dominicana", "república dominicana", "rd"]),
    "PR": ("Puerto Rico", "Latin America", ["puerto rico", "boricua"]),
    "GT": ("Guatemala", "Latin America", ["guatemala"]),
    "CR": ("Costa Rica", "Latin America", ["costa rica"]),
    "GB": ("United Kingdom", "Europe", ["uk", "united kingdom", "england", "scotland", "wales", "british"]),
    "IE": ("Ireland", "Europe", ["ireland", "irish"]),
    "ES": ("Spain", "Europe", ["españa", "espana", "spain"]),
    "PT": ("Portugal", "Europe", ["portugal", "tuga"]),
    "FR": ("France", "Europe", ["france", "français", "francais"]),
    "DE": ("Germany", "Europe", ["germany", "deutschland", "german"]),
    "AT": ("Austria", "Europe", ["austria", "österreich"]),
    "CH": ("Switzerland", "Europe", ["switzerland", "schweiz", "suisse"]),
    "IT": ("Italy", "Europe", ["italia", "italy", "italiano"]),
    "NL": ("Netherlands", "Europe", ["netherlands", "nederland", "dutch", "holland"]),
    "BE": ("Belgium", "Europe", ["belgium", "belgique", "belgië"]),
    "SE": ("Sweden", "Europe", ["sweden", "sverige", "svenska"]),
    "NO": ("Norway", "Europe", ["norway", "norge", "norsk"]),
    "DK": ("Denmark", "Europe", ["denmark", "danmark", "dansk"]),
    "FI": ("Finland", "Europe", ["finland", "suomi"]),
    "PL": ("Poland", "Europe", ["poland", "polska", "polski"]),
    "CZ": ("Czechia", "Europe", ["czech", "česko", "cesko", "czechia"]),
    "SK": ("Slovakia", "Europe", ["slovakia", "slovensko"]),
    "HU": ("Hungary", "Europe", ["hungary", "magyar", "magyarország"]),
    "RO": ("Romania", "Europe", ["romania", "românia", "romana", "română"]),
    "BG": ("Bulgaria", "Europe", ["bulgaria", "българия"]),
    "GR": ("Greece", "Europe", ["greece", "ελλάδα", "hellas"]),
    "RS": ("Serbia", "Europe", ["serbia", "srbija"]),
    "HR": ("Croatia", "Europe", ["croatia", "hrvatska"]),
    "BA": ("Bosnia", "Europe", ["bosnia", "bih"]),
    "AL": ("Albania", "Europe", ["albania", "shqipëri", "shqiperi"]),
    "UA": ("Ukraine", "Eastern Europe & Central Asia", ["ukraine", "україна", "ukraina"]),
    "RU": ("Russia", "Eastern Europe & Central Asia", ["russia", "россия", "rus"]),
    "KZ": ("Kazakhstan", "Eastern Europe & Central Asia", ["kazakhstan", "казахстан"]),
    "GE": ("Georgia", "Eastern Europe & Central Asia", ["sakartvelo"]),
    "AZ": ("Azerbaijan", "Eastern Europe & Central Asia", ["azerbaijan", "azərbaycan"]),
    "TR": ("Türkiye", "Middle East & North Africa", ["türkiye", "turkiye", "turkey", "türk", "turk", "türkçe", "turkce"]),
    "SA": ("Saudi Arabia", "Middle East & North Africa", ["saudi", "ksa", "السعودية"]),
    "AE": ("UAE", "Middle East & North Africa", ["uae", "dubai", "emirates", "الإمارات"]),
    "KW": ("Kuwait", "Middle East & North Africa", ["kuwait", "الكويت"]),
    "QA": ("Qatar", "Middle East & North Africa", ["qatar", "قطر"]),
    "IQ": ("Iraq", "Middle East & North Africa", ["iraq", "العراق"]),
    "JO": ("Jordan", "Middle East & North Africa", ["jordan", "الأردن"]),
    "LB": ("Lebanon", "Middle East & North Africa", ["lebanon", "لبنان"]),
    "EG": ("Egypt", "Middle East & North Africa", ["egypt", "مصر", "masr"]),
    "MA": ("Morocco", "Middle East & North Africa", ["morocco", "maroc", "المغرب", "moroccan"]),
    "DZ": ("Algeria", "Middle East & North Africa", ["algeria", "algérie", "dz", "الجزائر"]),
    "TN": ("Tunisia", "Middle East & North Africa", ["tunisia", "tunisie", "تونس"]),
    "LY": ("Libya", "Middle East & North Africa", ["libya", "ليبيا"]),
    "IL": ("Israel", "Middle East & North Africa", ["israel", "ישראל"]),
    "IR": ("Iran", "Middle East & North Africa", ["iran", "ایران"]),
    "NG": ("Nigeria", "Sub-Saharan Africa", ["nigeria", "naija"]),
    "ZA": ("South Africa", "Sub-Saharan Africa", ["south africa", "mzansi"]),
    "KE": ("Kenya", "Sub-Saharan Africa", ["kenya"]),
    "GH": ("Ghana", "Sub-Saharan Africa", ["ghana"]),
    "IN": ("India", "South Asia", ["india", "bharat", "desi"]),
    "PK": ("Pakistan", "South Asia", ["pakistan"]),
    "BD": ("Bangladesh", "South Asia", ["bangladesh"]),
    "JP": ("Japan", "East Asia", ["japan", "日本"]),
    "KR": ("South Korea", "East Asia", ["korea", "한국"]),
    "CN": ("China", "East Asia", ["china", "中国"]),
    "TW": ("Taiwan", "East Asia", ["taiwan", "台灣"]),
    "HK": ("Hong Kong", "East Asia", ["hong kong", "香港"]),
    "PH": ("Philippines", "Southeast Asia", ["philippines", "pinoy", "pinay", "pilipinas"]),
    "ID": ("Indonesia", "Southeast Asia", ["indonesia"]),
    "MY": ("Malaysia", "Southeast Asia", ["malaysia"]),
    "SG": ("Singapore", "Southeast Asia", ["singapore"]),
    "TH": ("Thailand", "Southeast Asia", ["thailand", "ไทย"]),
    "VN": ("Vietnam", "Southeast Asia", ["vietnam", "việt nam"]),
    "AU": ("Australia", "Australia", ["australia", "australian", "aussie", "straya", "aus", "sydney", "melbourne", "brisbane", "perth", "adelaide", "gold coast", "canberra", "hobart", "darwin", "aest", "aedt", "awst", "acst", "acdt"]),
    "NZ": ("New Zealand", "Oceania", ["new zealand", "nz", "kiwi"]),
}

# Short/ambiguous aliases only count when they are a whole tag or a [XX]
# code in the title, never as a loose word in the title.
TAG_ONLY = {"arg", "br", "rd", "uk", "rus", "turk", "türk", "dz", "nz", "bih",
            "desi", "kiwi", "america", "german", "masr", "ksa"}

# language code -> (country guess or None, region guess or None)
LANGUAGE_HINTS = {
    "tr": ("TR", None), "pl": ("PL", None), "it": ("IT", None), "ja": ("JP", None),
    "ko": ("KR", None), "vi": ("VN", None), "th": ("TH", None), "id": ("ID", None),
    "uk": ("UA", None), "ro": ("RO", None), "el": ("GR", None), "nl": ("NL", None),
    "sv": ("SE", None), "no": ("NO", None), "da": ("DK", None), "fi": ("FI", None),
    "cs": ("CZ", None), "hu": ("HU", None), "he": ("IL", None), "bg": ("BG", None),
    "tl": ("PH", None), "fil": ("PH", None), "fa": ("IR", None), "hr": ("HR", None),
    "sr": ("RS", None), "ms": ("MY", None), "hi": ("IN", None), "de": ("DE", None),
    "ru": (None, "Eastern Europe & Central Asia"),
    "es": (None, "Latin America"), "pt": ("BR", None),
    "ar": (None, "Middle East & North Africa"), "fr": (None, None),
    "en": (None, None), "zh": (None, "East Asia"),
}

LANGUAGE_NAMES = {
    "en": "English", "es": "Spanish", "pt": "Portuguese", "tr": "Turkish",
    "ar": "Arabic", "fr": "French", "de": "German", "it": "Italian",
    "ru": "Russian", "pl": "Polish", "nl": "Dutch", "ro": "Romanian",
    "el": "Greek", "uk": "Ukrainian", "cs": "Czech", "hu": "Hungarian",
    "sv": "Swedish", "no": "Norwegian", "da": "Danish", "fi": "Finnish",
    "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "vi": "Vietnamese",
    "th": "Thai", "id": "Indonesian", "tl": "Filipino", "fil": "Filipino",
    "hi": "Hindi", "he": "Hebrew", "bg": "Bulgarian", "sr": "Serbian",
    "hr": "Croatian", "fa": "Persian", "ms": "Malay",
}
_NAME_TO_CODE = {v.lower(): k for k, v in LANGUAGE_NAMES.items()}

_FLAG_RE = re.compile("([\U0001F1E6-\U0001F1FF])([\U0001F1E6-\U0001F1FF])")
_CODE_RE = re.compile(r"[\[\(|]\s*([A-Za-z]{2})\s*[\]\)|]")

_ALIAS = {}
for _iso, (_n, _r, _aliases) in COUNTRIES.items():
    for _a in _aliases:
        _ALIAS[_a] = _iso
# longest first so "south africa" wins over "africa"-like partials
_TITLE_ALIASES = sorted((a for a in _ALIAS if a not in TAG_ONLY), key=len, reverse=True)
_TITLE_RE = re.compile(r"(?<!\w)(" + "|".join(re.escape(a) for a in _TITLE_ALIASES) + r")(?!\w)")


def normalise_language(lang):
    l = (lang or "").strip().lower()
    if not l:
        return ""
    if l in LANGUAGE_NAMES:
        return l
    if l in _NAME_TO_CODE:
        return _NAME_TO_CODE[l]
    return l.split("-")[0].split("_")[0]


def language_name(code):
    return LANGUAGE_NAMES.get(code, code.upper() if code else "Unknown")


def _result(iso, confidence, source, lang, region=None):
    if iso:
        name, reg, _ = COUNTRIES[iso]
        return {"country": iso, "country_name": name, "region": reg,
                "confidence": confidence, "source": source, "language": lang}
    return {"country": None, "country_name": "Unknown", "region": region or "Unknown",
            "confidence": confidence, "source": source, "language": lang}


def infer_location(title, tags, language):
    lang = normalise_language(language)
    title = title or ""

    for a, b in _FLAG_RE.findall(title):
        iso = chr(ord(a) - 0x1F1E6 + 65) + chr(ord(b) - 0x1F1E6 + 65)
        if iso == "UK":
            iso = "GB"
        if iso in COUNTRIES:
            return _result(iso, "high", "flag emoji in title", lang)

    for t in tags or []:
        key = str(t).strip().lower()
        if key in _ALIAS:
            return _result(_ALIAS[key], "high", f"tag “{t}”", lang)

    for code in _CODE_RE.findall(title):
        iso = code.upper()
        if iso == "UK":
            iso = "GB"
        if iso in COUNTRIES:
            return _result(iso, "medium", f"[{code}] in title", lang)

    m = _TITLE_RE.search(title.lower())
    if m:
        return _result(_ALIAS[m.group(1)], "medium", f"“{m.group(1)}” in title", lang)

    country, region = LANGUAGE_HINTS.get(lang, (None, None))
    if country:
        return _result(country, "low", f"stream language ({language_name(lang)})", lang)
    if region:
        return _result(None, "low", f"stream language ({language_name(lang)})", lang, region)
    return _result(None, "unknown", "no location signal", lang)
