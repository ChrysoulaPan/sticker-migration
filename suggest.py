"""Guess LastSticker album IDs: publisher_description_year.

Two sources, in this order:
1. Your own mappings: if another album of the same series is already mapped, its ID is reused
   with this album's year. Every album you map makes the next suggestions better.
2. Text rules on the stickeristas address. Extend the tables below as patterns emerge.
"""
import re
import unicodedata
from collections import Counter
from urllib.parse import unquote

DEFAULT_PUBLISHER = "panini"
WORDS = {"ποδοσφαιρο": "podosfairo"}  # whole-word translations
PHRASES = {  # applied to the words joined with "_"
    "admiral_bundesliga_osterreich": "austria_bundesliga",
    "osterreichische_fusball_bundesliga": "austria_bundesliga",
    "baseball_sticker_album": "baseball",
    "nba_basketball": "nba",
    "motogp": "moto_gp",
    "official_trade_card_collection": "",
}
NO_HOST = ("fifa_world_cup", "uefa_euro")  # these IDs leave out the host country
HOSTS = {"mexico", "munchen", "argentina", "espana", "italy", "italia", "france", "germany",
         "usa", "portugal", "brazil", "russia", "qatar", "south_africa", "korea", "japan"}
OLYMPICS = ("munchen", "montreal", "moscow")
SEASON = re.compile(r"(?<![a-z0-9])((?:19|20)\d\d)[-_](\d{4}|\d\d)(?![0-9])")
YEAR = re.compile(r"(?<![a-z0-9])((?:19|20)\d\d)(?![0-9])")


def plain(word):
    """Lower case without accents."""
    return "".join(c for c in unicodedata.normalize("NFD", word.lower()) if not unicodedata.combining(c))


def publisher_of(lines):
    """The brand shown just above "Χρονιά:" on a stickeristas album page. `lines` are its visible texts."""
    for before, line in zip(lines, lines[1:]):
        if plain(line).startswith(plain("Χρονιά")):
            name = re.sub(r"[^a-z0-9]+", "_", plain(before)).strip("_")
            return name if name and name.count("_") < 2 else ""
    return ""


def split_slug(slug):
    """(words, year) from a stickeristas slug. The year is '1980', '1980-1981' or ''."""
    text = plain(unquote(slug.strip("/")))
    year = ""
    if m := SEASON.search(text):
        end = m[2] if len(m[2]) == 4 else m[1][:2] + m[2]
        if int(end) == int(m[1]) + 1:
            year = f"{m[1]}-{end}"
            text = text[:m.start()] + text[m.end():]
    if not year:
        found = list(YEAR.finditer(text))
        if found:
            m = found[-1]
            year, text = m[1], text[:m.start()] + text[m.end():]
        elif m := re.search(r"-([789]\d)$", text):  # 76 -> 1976
            year, text = "19" + m[1], text[:m.start()]
    words = [WORDS.get(w, w) for w in re.split(r"[-_\s]+", text) if w]
    # the site adds a number to repeated addresses (bambi-2-2, snow-white-3)
    if len(words) > 1 and re.fullmatch(r"[2-9]", words[-1]):
        words.pop()
    return words, year


def rules(slug, publisher=""):
    """Candidate IDs from the text rules, best first."""
    words, year = split_slug(slug)
    if not words:
        return []
    publisher = publisher or DEFAULT_PUBLISHER
    text = "_".join(words)
    for old, new in PHRASES.items():
        text = text.replace(old, new)
    suffix = ""
    if m := re.search(r"_(european|u_s)_edition$", text):
        text = text[:m.start()]
        suffix = "_euro" if m[1] == "european" else ""
    for event in NO_HOST:
        if text.startswith(event + "_"):
            text = "_".join([event] + [w for w in text[len(event) + 1:].split("_") if w not in HOSTS])
    for city in OLYMPICS:
        if text == city or text.endswith("_olympique_" + city):
            text = "olympic_games_" + city
    if text == "fifa_365" and len(year) == 4:  # "FIFA 365 2022" is the 2021-2022 season
        year = f"{int(year) - 1}-{year}"
    if text.startswith(publisher + "_"):  # the brand is already part of the name
        text = text[len(publisher) + 1:]
    text = re.sub(r"[^\w\-]", "", re.sub(r"_+", "_", text)).strip("_")
    if not text or not text.isascii():
        return []
    join = lambda *parts: "_".join(p for p in parts if p)
    out = [join(publisher, text, year) + suffix]
    if m := re.search(r"_([2-9])$", text):  # sequels are often written toy_story-2
        out.append(join(publisher, text[:m.start()] + "-" + m[1], year) + suffix)
    if text.startswith("the_"):
        out.append(join(publisher, text[4:], year) + suffix)
    if year:
        out.append(join(publisher, text) + suffix)
    return out


def series(slug):
    """What albums of one series have in common: the slug without its year."""
    return "_".join(split_slug(slug)[0])


def learn(mapped):
    """{series: ID template} from (slug, LastSticker ID) pairs that are known to be right."""
    found = {}
    for slug, ls_id in mapped:
        year = split_slug(slug)[1]
        # only dated series: without a year there is nothing to carry over to a sibling
        if not year or ls_id.count(year) != 1:
            continue
        found.setdefault(series(slug), Counter())[ls_id.replace(year, "{year}")] += 1
    return {name: templates.most_common(1)[0][0] for name, templates in found.items()}


def suggestions(slug, publisher="", learned=None):
    """Candidate IDs, best first."""
    out = []
    year = split_slug(slug)[1]
    template = (learned or {}).get(series(slug))
    if template and year:
        out.append(template.replace("{year}", year))
    return list(dict.fromkeys(out + rules(slug, publisher)))
