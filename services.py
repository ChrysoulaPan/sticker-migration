"""What the app does, independent of the UI: store pages, parse, compare, import."""
import csv
import gzip
import hashlib
import re
import unicodedata
from collections import Counter
from pathlib import Path
from html import unescape
from urllib.parse import unquote, urljoin

import pandas as pd
from bs4 import BeautifulSoup
from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects import postgresql, sqlite

import check_footnotes as ls_tools
import stickeristas_audit as audit
import suggest
from db import LS, SS, Activity, Album, CsvFile, Finding, Mapping, Page, Run, Sticker, now

KEEP_PAGES = 2


class Rejected(Exception):
    """The page is not a usable album page; nothing was saved."""


def external_id(url):
    return url.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]


def get_album(s, site, url_or_id):
    """Find or create an album from its URL (or, for LastSticker, its ID)."""
    key = external_id(url_or_id.strip())
    if not key:
        raise Rejected("Empty album ID.")
    if site == LS:
        url = ls_tools.LS + key
    else:
        url = url_or_id.strip()
        key = key.lower()
    album = s.scalar(select(Album).where(Album.site == site, Album.external_id == key))
    if not album:
        album = Album(site=site, external_id=key, url=url, title="", year="", declared_total="")
        s.add(album)
        s.flush()
    return album


def set_mapping(s, ss, ls_value, state="confirmed"):
    mapping = s.get(Mapping, ss.id)
    if not (ls_value or "").strip():
        if mapping:
            s.delete(mapping)
            clear_findings(s, ss.id, "laststicker")
        return
    ls = get_album(s, LS, ls_value)
    if not mapping:
        s.add(Mapping(ss_album_id=ss.id, ls_album_id=ls.id, state=state, check_status=""))
    elif mapping.ls_album_id != ls.id:
        if state == "guess" and mapping.state == "confirmed":
            return
        mapping.ls_album_id, mapping.state, mapping.check_status = ls.id, state, ""
        clear_findings(s, ss.id, "laststicker")
    s.flush()


def latest_page(s, album_id):
    return s.scalar(select(Page).where(Page.album_id == album_id).order_by(Page.captured_at.desc(), Page.id.desc()).limit(1))


def html_of(page):
    return gzip.decompress(page.html_gzip).decode("utf-8")


def parse(site, html):
    """(rows for the sticker table, year, total, title)"""
    if re.search(r"<title>\s*(Just a moment|Attention Required)", html):
        raise Rejected("This is a Cloudflare page, not the album.")
    if site == SS:
        rows = [(code, title, title, section, "") for code, title, section in audit.checklist(html)]
        year, total = audit.info_of(html)
        title = audit.title_of(html, "")
    else:
        rows = [(no, raw, clean, section, kind)
                for no, (raw, clean, section, kind) in ls_tools.parse_laststicker(html).items()]
        year, total = ls_tools.laststicker_info(html)
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
        title = re.sub(r"<[^>]+>|Checklist", "", h1[1]).strip() if h1 else ""
    if not rows:
        raise Rejected("No checklist table found on the page.")
    return rows, year, total, title


def save_page(s, album, html, source):
    """Validate, store and parse a page, then refresh the findings it affects."""
    rows, year, total, title = parse(album.site, html)  # raises before anything changes
    data = html.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    page = latest_page(s, album.id)
    if page and page.content_hash == digest:
        page.captured_at = now()
    else:
        s.add(Page(album_id=album.id, source=source, html_gzip=gzip.compress(data), content_hash=digest))
        s.flush()
        old = s.scalars(select(Page.id).where(Page.album_id == album.id)
                        .order_by(Page.captured_at.desc(), Page.id.desc()).offset(KEEP_PAGES)).all()
        if old:
            s.execute(delete(Page).where(Page.id.in_(old)))
    album.title, album.year, album.declared_total = title or album.title, year, total
    s.execute(delete(Sticker).where(Sticker.album_id == album.id))
    s.execute(insert(Sticker), [
        dict(album_id=album.id, position=n, code=r[0], title=r[1], clean_title=r[2], section=r[3], type=r[4])
        for n, r in enumerate(rows)])
    if album.site == SS:
        save_activity(s, album.id, html)
        audit_album(s, album)
        compare_album(s, album)
    else:
        for ss_id in s.scalars(select(Mapping.ss_album_id).where(Mapping.ls_album_id == album.id)).all():
            compare_album(s, s.get(Album, ss_id))
    return len(rows)


def plain(text):
    """Lower case without accents, so Greek labels match however they are written."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c)).casefold()


def activity_of(html):
    """Collector counts and the needed/offered sums from a stickeristas album page."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = " ".join(plain(soup.get_text(" ")).split())

    def counter(label):
        m = re.search(r"(\d[\d.]*) ?" + plain(label), text)
        return int(m[1].replace(".", "")) if m else None

    out = dict(collectors=counter("Ενεργοί συλλέκτες"), completed=counter("την ολοκλήρωσαν"),
               needed=None, offered=None)
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        head = [plain(c.get_text(" ", strip=True)) for c in trs[0].find_all(["th", "td"])] if trs else []
        columns = {key: i for key, label in (("needed", "Αναζητούν"), ("offered", "Προσφέρουν"))
                   for i, h in enumerate(head) if h.startswith(plain(label)) and "/" not in h}
        if len(columns) < 2:
            continue
        for key, i in columns.items():
            cells = [tr.find_all(["td", "th"]) for tr in trs[1:]]
            values = [c[i].get_text(strip=True) for c in cells if len(c) > i]
            out[key] = sum(int(v) for v in values if v.isdigit())
        break
    return out


def save_activity(s, album_id, html):
    """Insert or update in one statement, so two runs saving the same album cannot collide."""
    values = activity_of(html)
    dialect = postgresql if s.get_bind().dialect.name == "postgresql" else sqlite
    s.execute(dialect.insert(Activity).values(album_id=album_id, **values)
              .on_conflict_do_update(index_elements=[Activity.album_id], set_=values))


def fill_activity(sessions, progress=lambda done, total: None):
    """Read the activity of stickeristas pages saved before it was recorded. Downloads nothing.

    One transaction per album: an interrupted run keeps what it has done.
    """
    with sessions() as s:
        ids = s.scalars(select(Album.id).where(
            Album.site == SS, Album.id.in_(select(Page.album_id)),
            Album.id.not_in(select(Activity.album_id)))).all()
    for n, album_id in enumerate(ids, 1):
        with sessions() as s, s.begin():
            save_activity(s, album_id, html_of(latest_page(s, album_id)))
        progress(n, len(ids))
    return len(ids)


def usage(activity):
    """'nobody', 'collectors only', 'in use' or 'unknown'."""
    if activity is None or (activity.needed is None and activity.collectors is None):
        return "unknown"
    if (activity.needed or 0) + (activity.offered or 0) > 0:
        return "in use"
    if activity.needed is None:  # only the counter is known
        return "collectors only" if activity.collectors else "unknown"
    return "collectors only" if activity.collectors else "nobody"


def laststicker_rows(html, ls_id):
    """(checklist rows without footnote text, has an extended checklist). "footnote" marks rows that had one."""
    soup = BeautifulSoup(html, "html.parser")
    info = soup.find("p", class_="big_text")
    card_album = bool(info) and bool(re.search("Total cards:|Συνολικές κάρτες", info.get_text(), re.I))
    extended = any(re.search(rf"/cards/{re.escape(ls_id)}/checklist/?(?:[?#]|$)", a["href"]) for a in soup.find_all("a", href=True))
    table = soup.find("table", id="checklist")
    rows = []
    for row in (table.find("tbody") or table).find_all("tr") if table else []:
        notes = row.select("div.pz")
        for pz in notes:
            pz.parent.decompose()  # puzzle piece footnote
        cols = row.find_all(["td", "th"])
        if len(cols) < 4 or not row.find("td"):
            continue
        no, title, section, kind = [c.get_text(strip=True) for c in cols[:4]]
        if no.lower() == "no." or title.lower() == "title":
            continue
        category = "card" if card_album or re.search("card|κάρτ", kind, re.I) else "sticker"
        rows.append({"No.": no, "Title": title, "Section": section, "Type": kind, "Category": category,
                     "footnote": bool(notes)})
    return rows, extended


def csv_bytes(rows):
    """The same columns and format as app.py and the bookmarklet."""
    return pd.DataFrame(rows, columns=["No.", "Title", "Section", "Type", "Category"]).to_csv(index=False).encode("utf-8")


def laststicker_csv(html, ls_id):
    rows, extended = laststicker_rows(html, ls_id)
    return csv_bytes(rows), extended


def read_checklist_csv(data):
    """[(No., Title)] from an uploaded CSV, also if Excel re-saved it."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1253", errors="replace")
    header = text.split("\n", 1)[0]
    table = list(csv.reader(text.splitlines(keepends=True), delimiter=max(",;\t", key=header.count)))
    names = [c.strip().lower() for c in table[0]] if table else []
    if "no." not in names or "title" not in names:
        raise Rejected("Not a checklist CSV: it needs the columns No. and Title.")
    no, title = names.index("no."), names.index("title")
    return [(r[no], r[title]) for r in table[1:] if len(r) > max(no, title)]


def save_csv(s, filename, data):
    """Create the LastSticker album named by <album_id>.csv and keep the file."""
    stem = re.sub(r"\s*\(\d+\)$", "", filename.rsplit(".", 1)[0]).strip()  # Windows adds " (1)" to copies
    if not re.fullmatch(r"[\w\-]+", stem):
        raise Rejected("The file name must be the LastSticker album ID, for example panini_duck_tales.csv.")
    read_checklist_csv(data)  # raises before anything is created
    album = get_album(s, LS, stem)
    s.merge(CsvFile(album_id=album.id, filename=filename, content=data, uploaded_at=now()))
    s.flush()
    return album


def check_csv(file_rows, page_rows):
    """Compare an uploaded CSV with the saved page, matching rows by No."""
    def text(value):
        return " ".join(unicodedata.normalize("NFC", value).split())

    def keyed(pairs):
        seen, out = Counter(), {}
        for no, value in pairs:
            no = no.strip().lstrip("0") or "0"  # Excel drops leading zeros
            out[no, seen[no]] = value
            seen[no] += 1
        return out

    mine = keyed(file_rows)
    theirs = keyed((r["No."], r) for r in page_rows)
    footnote, other = [], []
    for key, title in mine.items():
        row = theirs.get(key)
        if row and text(title) != text(row["Title"]):
            (footnote if row["footnote"] else other).append((row["No."], title, row["Title"]))
    return dict(footnote=footnote, other=other, only_csv=len(mine.keys() - theirs.keys()),
                only_page=len(theirs.keys() - mine.keys()), page_footnotes=sum(r["footnote"] for r in page_rows))


def ls_albums(s):
    """{LastSticker ID: details} for every album that is mapped or has an uploaded CSV."""
    albums = {a.id: a for a in s.scalars(select(Album))}  # one query, not one per mapping
    mapped = {m.ls_album_id: albums[m.ss_album_id] for m in s.scalars(select(Mapping))}
    wanted = set(mapped) | set(s.scalars(select(CsvFile.album_id)))
    counts = dict(s.execute(select(Sticker.album_id, func.count()).group_by(Sticker.album_id)).all())
    out = {}
    for album in albums.values():
        if album.id in wanted:
            ss = mapped.get(album.id)
            out[album.external_id] = dict(
                id=album.id, ls_id=album.external_id, ls_url=album.url, ls_rows=counts.get(album.id, 0),
                title=(ss.title if ss else "") or album.title or album.external_id)
    return dict(sorted(out.items(), key=lambda item: item[1]["title"].casefold()))


def latest_pages(s, album_ids):
    """{album id: (page id, content hash)} of the newest saved pages, without loading their HTML."""
    out = {}
    for album_id, page_id, digest in s.execute(
            select(Page.album_id, Page.id, Page.content_hash).where(Page.album_id.in_(album_ids))
            .order_by(Page.captured_at, Page.id)):
        out[album_id] = (page_id, digest)
    return out


def stickers(s, album_id):
    return s.scalars(select(Sticker).where(Sticker.album_id == album_id).order_by(Sticker.position)).all()


def clear_findings(s, ss_id, check):
    s.execute(delete(Finding).where(Finding.ss_album_id == ss_id, Finding.check == check))


def replace_findings(s, ss_id, check, found):
    """Replace one check's findings, keeping the fixed/ignored choices."""
    old = {(f.code, f.label, f.issue): f.state for f in s.scalars(
        select(Finding).where(Finding.ss_album_id == ss_id, Finding.check == check))}
    clear_findings(s, ss_id, check)
    if found:
        s.execute(insert(Finding), [
            dict(ss_album_id=ss_id, check=check, state=old.get((f["code"], f["label"], f["issue"]), "open"), **f)
            for f in found])


def audit_album(s, ss):
    rows = [(x.code, x.title, x.section) for x in stickers(s, ss.id)]
    replace_findings(s, ss.id, "audit", [
        dict(code=code, label=label, issue=issue, severity=severity, suggested_fix=fix)
        for code, label, _, issue, severity, fix in audit.analyse(rows)])


def compare_album(s, ss):
    """Compare with the mapped LastSticker album. Returns the status text."""
    mapping = s.get(Mapping, ss.id)
    if not mapping:
        return ""
    rows = [(x.code, x.title, x.section) for x in stickers(s, ss.id)]
    theirs = {x.code: (x.title, x.clean_title, x.section, x.type) for x in stickers(s, mapping.ls_album_id)}
    found = []
    ls = s.get(Album, mapping.ls_album_id)
    differ = bool(theirs) and both_differ(ss, ls)
    if not theirs and mapping.check_status == NOT_FOUND:
        pass
    elif not rows or not theirs:
        mapping.check_status = QUESTIONABLE if differ else ""
    else:
        key = ls_tools.key
        same = sum(c in theirs and key(label) in (key(theirs[c][0]), key(theirs[c][1])) for c, label, _ in rows)
        if same < len(rows) * 0.5:
            mapping.check_status = f"doubtful: only {same}/{len(rows)} rows agree"
            if differ:
                mapping.check_status = f"{QUESTIONABLE}; {same}/{len(rows)} rows agree"
        else:
            if differ:
                mapping.check_status = f"{QUESTIONABLE}; {same}/{len(rows)} rows agree"
            else:
                mapping.check_status, mapping.state = "OK", "confirmed"
            found = [dict(code=code, label=label, issue=verdict, suggested_fix=fix,
                          severity="high" if verdict == "FOOTNOTE CONFIRMED" else "")
                     for code, label, _, _, verdict, fix in ls_tools.compare(rows, theirs)]
    replace_findings(s, ss.id, "laststicker", found)
    return mapping.check_status


NOT_FOUND = "not found on LastSticker"
QUESTIONABLE = "questionable: year and total differ"


def both_differ(a, b):
    """True only if both albums state a year and a total, and neither matches."""
    def first(pattern, text):
        m = re.search(pattern, text or "")
        return m[0] if m else None

    pairs = [(first(r"\d{4}", a.year), first(r"\d{4}", b.year)),
             (first(r"\d+", a.declared_total), first(r"\d+", b.declared_total))]
    return all(x and y and x != y for x, y in pairs)


def mark_not_found(s, ls_id):
    """LastSticker has no page for this ID: flag every mapping that uses it."""
    album = s.scalar(select(Album).where(Album.site == LS, Album.external_id == ls_id))
    if album and not latest_page(s, album.id):
        for mapping in s.scalars(select(Mapping).where(Mapping.ls_album_id == album.id)):
            mapping.check_status = NOT_FOUND


def reread_info(s, album):
    """Read year and total again from the saved page, in case the reading rules changed."""
    page = latest_page(s, album.id)
    if page:
        read = audit.info_of if album.site == SS else ls_tools.laststicker_info
        album.year, album.declared_total = read(html_of(page))


def suggest_mappings(s, album_ids=(), progress=lambda done, total: None):
    """Guess IDs for stickeristas albums that have no mapping. Existing mappings are never touched.

    Returns (suggested, already mapped, could not be guessed).
    """
    albums = {a.id: a for a in s.scalars(select(Album))}
    maps = {m.ss_album_id: m for m in s.scalars(select(Mapping))}
    wanted = set(album_ids) or {i for i, a in albums.items() if a.site == SS}
    todo = sorted((albums[i] for i in wanted - maps.keys()), key=lambda a: a.external_id)
    # learn only from mappings that were checked against the page and agreed
    learned = suggest.learn((albums[m.ss_album_id].external_id, albums[m.ls_album_id].external_id)
                            for m in maps.values() if m.check_status == "OK")
    used = {albums[m.ls_album_id].external_id for m in maps.values()}
    pages = latest_pages(s, [a.id for a in todo])
    html = {p.id: p.html_gzip for p in s.execute(
        select(Page.id, Page.html_gzip).where(Page.id.in_([page_id for page_id, _ in pages.values()])))}
    captured = set(s.scalars(select(Sticker.album_id).distinct()))
    done = unknown = 0
    for n, ss in enumerate(todo, 1):
        publisher = ""
        if ss.id in pages:
            soup = BeautifulSoup(gzip.decompress(html[pages[ss.id][0]]).decode("utf-8"), "html.parser")
            publisher = suggest.publisher_of(list(soup.stripped_strings))
        # two stickeristas albums rarely share one LastSticker album, so take the first free guess
        guess = next((g for g in suggest.suggestions(ss.external_id, publisher, learned) if g not in used), "")
        if guess:
            set_mapping(s, ss, guess, "guess")
            used.add(guess)
            if s.get(Mapping, ss.id).ls_album_id in captured:
                compare_album(s, ss)
            done += 1
        else:
            unknown += 1
        progress(n, len(todo))
    return done, len(wanted & maps.keys()), unknown


def refresh_stickeristas(s, ss, delay=1.0):
    html = audit.fetch(ss.url, delay, refresh=True)
    if html is None:
        raise Rejected("The page was not found on stickeristas.")
    return save_page(s, ss, html, "download")


def list_titles():
    """{album URL: title} from the list pages that album_links has just downloaded."""
    titles = {}
    for n in range(1, 101):
        url = f"{audit.BASE}/album/" if n == 1 else f"{audit.BASE}/album/page/{n}/"
        html = audit.fetch(url, 1.0)
        found = re.findall(r'<a\b([^>]*href=["\']([^"\'#?]*/albums/[^"\'#?]+)["\'][^>]*)>(.*?)</a>', html or "", re.S)
        if not found:
            break
        for attrs, href, inner in found:
            alt = re.search(r'\b(?:title|alt|aria-label)=["\']([^"\']+)', attrs + inner)
            text = " ".join(unescape(re.sub(r"<[^>]+>", " ", inner)).split()) or (unescape(alt[1]) if alt else "")
            if text:
                titles.setdefault(urljoin(audit.BASE, unescape(href)), text)
    return titles


def sync_album_list(s):
    links = audit.album_links(1.0)
    titles = list_titles()
    for link in links:
        album = get_album(s, SS, link)
        album.title = album.title or titles.get(link, "")
    return len(links)


def log(sessions, kind, album_id, status, error=""):
    with sessions() as s, s.begin():
        s.add(Run(kind=kind, album_id=album_id, status=status, error=str(error)[:2000]))


def overview(s):
    """One dict per stickeristas album, without loading any saved HTML."""
    albums = {a.id: a for a in s.scalars(select(Album))}
    maps = {m.ss_album_id: m for m in s.scalars(select(Mapping))}
    counts = dict(s.execute(select(Sticker.album_id, func.count()).group_by(Sticker.album_id)).all())
    saved = dict(s.execute(select(Page.album_id, func.max(Page.captured_at)).group_by(Page.album_id)).all())
    open_high = Counter(dict(s.execute(
        select(Finding.ss_album_id, func.count(func.distinct(Finding.code)))
        .where(Finding.state == "open", Finding.severity.in_(("high", "medium")))
        .group_by(Finding.ss_album_id)).all()))
    acts = {x.album_id: x for x in s.scalars(select(Activity))}
    out = []
    for a in albums.values():
        if a.site != SS:
            continue
        m = maps.get(a.id)
        b = albums[m.ls_album_id] if m else None
        out.append(dict(
            id=a.id, album_id=unquote(a.external_id), url=a.url,
            title=a.title or unquote(a.external_id).replace("-", " ").title(),
            ls_id=b.external_id if b else "", ls_url=b.url if b else None,
            year=a.year, ls_year=b.year if b else "", total=a.declared_total,
            ls_total=b.declared_total if b else "",
            rows=counts.get(a.id, 0), ls_rows=counts.get(b.id, 0) if b else 0,
            saved=saved.get(a.id), ls_saved=saved.get(b.id) if b else None,
            mapping=m.state if m else "", status=m.check_status if m else "",
            to_fix=open_high[a.id], usage=usage(acts.get(a.id)),
            **{k: getattr(acts.get(a.id), k, None) for k in ("collectors", "completed", "needed", "offered")}))
    return sorted(out, key=lambda r: r["title"].casefold())


def import_folder(sessions, folder, progress=print):
    """One-time import of the script outputs: CSV files plus the cache and cache_laststicker folders."""
    folder = Path(folder)

    def records(name):
        path = folder / name
        rows = audit.read_rows(path) if path.exists() else []
        return [dict(zip(rows[0], r)) for r in rows[1:]] if rows else []

    listed, mapped = records("stickeristas_albums.csv"), records("laststicker_map.csv")
    with sessions() as s, s.begin():
        for r in listed + mapped:
            album = get_album(s, SS, r["url"])
            album.title = album.title or r.get("album", "")
        for r in mapped:
            value = (r.get("laststicker_id") or "").strip()
            if value:
                set_mapping(s, get_album(s, SS, r["url"]), value,
                            "confirmed" if r.get("source") == "edited" else "guess")
        targets = [(a.id, a.site, a.url, a.external_id) for a in s.scalars(select(Album))]
    done, failed = Counter(), []
    for album_id, site, url, key in sorted(targets, key=lambda t: t[1] != SS):
        path = (folder / "cache" / (hashlib.sha1(url.encode()).hexdigest() + ".html") if site == SS
                else folder / "cache_laststicker" / f"{key}.html")
        if not path.exists():
            continue
        try:
            with sessions() as s, s.begin():  # one transaction per album, so a bad page stops nothing
                if latest_page(s, album_id):
                    continue
                save_page(s, s.get(Album, album_id), path.read_text(encoding="utf-8"), "import")
            done[site] += 1
            progress(f"{site}: {key}")
        except Exception as e:
            failed.append(f"{key}: {e}")
    return dict(albums=len({a for a, site, *_ in targets if site == SS}), pages=dict(done), failed=failed)
